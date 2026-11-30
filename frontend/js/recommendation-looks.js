import { IMAGE_STATUS_LABELS, LOOK_ROLE_LABELS, SLOT_LABELS, safeWardrobeImageUrl } from "./recommendation-model.js";
import { createManualSearch, explicitNameDetails } from "./image-search-assist.js?v=4e9cfb1";
import { isPlausibleProductImage } from "./product-image-check.js";

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function button(className, text, onClick) {
  const node = element("button", "button secondary-button " + className, text);
  node.type = "button";
  node.addEventListener("click", onClick);
  return node;
}

function fromWardrobe(look) {
  return look.role === "wardrobe_best" || look.role === "wardrobe_alternative";
}

export function wardrobePreview(look, compact = false) {
  if (!fromWardrobe(look)) return null;
  const preview = element("div", "cm-look-visual");
  for (const item of look.items) {
    const url = safeWardrobeImageUrl(item.image_url, item.item_id);
    if (!url) continue;
    const img = document.createElement("img");
    img.src = url;
    img.alt = item.name;
    img.loading = look.role === "wardrobe_best" ? "eager" : "lazy";
    img.addEventListener("error", () => {
      img.hidden = true;
      preview.dataset.missing = "true";
      if (compact && !preview.querySelector("img:not([hidden])")) {
        preview.replaceChildren(element("p", "cm-wardrobe-empty", "옷장 사진을 표시하지 못했어요."));
      }
    });
    preview.append(img);
  }
  if (!preview.childElementCount) {
    preview.append(element("p", "cm-wardrobe-empty", "등록된 옷장 사진이 없어요."));
  } else if (!compact) {
    preview.append(element("span", "cm-visual-caption", "MY WARDROBE"));
  }
  return preview;
}

export function lookItems(look) {
  const items = element("ul", "look-items");
  for (const item of look.items) {
    const row = element("li", "look-item");
    row.append(element("span", "look-slot", SLOT_LABELS[item.slot]), element("span", "look-item-name", item.name));
    items.append(row);
  }
  return items;
}

function detailItem(item, resolved, wardrobe) {
  const row = element("article", "look-detail-item");
  row.dataset.slot = item.slot;
  const body = element("div", "look-detail-item-body");
  body.append(element("span", "look-slot", SLOT_LABELS[item.slot]), element("h4", "look-detail-item-name", item.name));
  const source = resolved?.image;
  const matches = source && isPlausibleProductImage(item.name, source.title, item.slot);
  const url = wardrobe ? safeWardrobeImageUrl(item.image_url, item.item_id) : matches && source.url;
  const notice = element("p", "look-detail-meta");
  notice.hidden = true;
  if (url) {
    const img = element("img", "look-detail-photo");
    img.alt = wardrobe ? item.name : source.title;
    img.loading = "lazy";
    img.decoding = "async";
    img.referrerPolicy = "no-referrer";
    img.addEventListener("error", () => {
      img.remove();
      notice.textContent = "사진을 표시하지 못했어요.";
      notice.hidden = false;
    }, { once: true });
    img.src = url;
    row.append(img);
  } else if (wardrobe || resolved) {
    if (wardrobe) notice.textContent = "등록된 옷장 사진 없음";
    else if (resolved.status.startsWith("provider_")) notice.textContent = IMAGE_STATUS_LABELS[resolved.status];
    else notice.textContent = "참고 사진 없음";
    notice.hidden = false;
  }
  body.append(notice);
  if (!wardrobe) {
    const { colors, fits } = explicitNameDetails(item.name);
    const attributes = [...colors, ...fits];
    if (attributes.length) body.append(element("p", "look-detail-meta", attributes.join(" · ")));
    if (matches) {
      const credit = element("p", "look-detail-source");
      if (source.title !== item.name) credit.append(element("span", "", source.title));
      if (source.source_url) {
        const link = element("a", "look-image-source", source.source_name || "상품 출처 보기");
        link.href = source.source_url;
        link.target = "_blank";
        link.rel = "noopener noreferrer";
        link.referrerPolicy = "no-referrer";
        credit.append(link);
      } else if (source.source_name) credit.append(element("span", "", source.source_name));
      if (credit.childElementCount) body.append(credit);
    }
    body.append(createManualSearch(item));
  }
  row.append(body);
  return row;
}

export function createLookBrowser({ page, grid, interactions, imageRecord, showImages, renderResults, controls, onOpen }) {
  let recommendationId = null, selected = null, openerTop = 0;

  function reset() {
    recommendationId = null;
    selected = null;
    openerTop = 0;
    delete page.dataset.lookView;
  }
  function openLook(look) {
    openerTop = controls.get(look.look_id).toggle.getBoundingClientRect().top;
    onOpen();
    selected = look.look_id;
    if (!fromWardrobe(look) && imageRecord(selected).phase === "idle") {
      void showImages(selected, false);
    } else {
      renderResults();
    }
    const back = grid.querySelector(".look-detail-back");
    back?.focus({ preventScroll: true });
    back?.scrollIntoView({ block: "start" });
  }
  function closeLook() {
    const lastLook = selected;
    selected = null;
    renderResults();
    const opener = controls.get(lastLook)?.toggle;
    const target = opener?.disabled ? opener.closest("article").querySelector(".look-number") : opener;
    target?.focus({ preventScroll: true });
    if (opener) {
      const targetTop = Math.max(0, Math.min(openerTop, window.innerHeight - opener.offsetHeight));
      window.scrollBy({ top: opener.getBoundingClientRect().top - targetTop, behavior: "instant" });
    }
  }
  function summaryCard(look) {
    const card = element("article", "look-card");
    card.dataset.lookId = String(look.look_id);
    card.dataset.role = look.role;
    card.dataset.status = look.status;
    const header = element("div", "look-card-header"), number = element("h4", "look-number", "LOOK " + look.look_id);
    number.tabIndex = -1;
    header.append(number);
    const available = look.status === "available";
    if (available) header.append(interactions.mount(recommendationId, look, { feedback: false }));
    card.append(header, element("p", "look-style", look.style || "추천 가능한 조합이 없어요"));
    if (!available) {
      card.append(element("p", "look-reason", look.reason));
      return card;
    }
    const preview = wardrobePreview(look, true);
    if (preview) card.append(preview);
    const open = button("look-detail-open", fromWardrobe(look) ? "코디 상세 보기" : "사진·상품 보기", () => openLook(look));
    open.dataset.lookId = String(look.look_id);
    open.setAttribute("aria-label", "LOOK " + look.look_id + " " + open.textContent);
    card.append(lookItems(look), open);
    controls.set(look.look_id, { toggle: open });
    return card;
  }
  function group(title, className, looks) {
    const region = element("section", "look-group " + className);
    const heading = element("h3", "look-group-title", title);
    heading.id = className + "-heading";
    region.setAttribute("aria-labelledby", heading.id);
    heading.append(element("small", "look-group-count", String(looks.length)));
    const cards = element("div", "look-group-cards");
    for (const look of looks) cards.append(summaryCard(look));
    region.append(heading, cards);
    return region;
  }
  function detail(look) {
    const article = element("article", "look-detail");
    article.dataset.lookId = String(look.look_id);
    const back = button("look-detail-back", "← 코디 목록", closeLook);
    const header = element("header", "look-detail-header");
    header.append(element("span", "look-number", "LOOK " + look.look_id), element("span", "look-role", LOOK_ROLE_LABELS[look.role]),
      element("h3", "look-detail-title", look.style));
    article.append(back, header, element("p", "look-reason", look.reason));
    const wardrobe = fromWardrobe(look);
    const record = imageRecord(look.look_id);
    if (!wardrobe) {
      const status = element("p", "look-detail-status");
      status.setAttribute("role", "status");
      status.textContent = record.error || (record.phase === "loading" ? "참고용 상품 사진을 찾고 있어요." : "");
      if (record.data?.items.some(item => item.status === "found")) {
        article.append(element("p", "look-detail-meta", "참고용 상품 사진은 추천 의류와 색상·핏이 다를 수 있어요."));
      }
      if (status.textContent) article.append(status);
      if (record.phase === "error") {
        const retry = button("look-detail-retry", "이미지 다시 확인", () => { void showImages(look.look_id, true); });
        controls.set(look.look_id, { toggle: retry });
        article.append(retry);
      }
    }
    const rows = element("div", "look-detail-items");
    look.items.forEach((item, index) => rows.append(detailItem(item, record.data?.items[index], wardrobe)));
    article.append(rows, interactions.mount(recommendationId, look));
    return article;
  }
  function render(result) {
    if (result.recommendation_id !== recommendationId) {
      reset();
      recommendationId = result.recommendation_id;
    }
    const look = selected === null ? null : result.looks.find(item => item.look_id === selected);
    page.dataset.lookView = look ? "detail" : "overview";
    const focused = document.activeElement;
    if (look) {
      const previous = grid.contains(focused);
      grid.replaceChildren(detail(look));
      if (previous) grid.querySelector(".look-detail-back").focus({ preventScroll: true });
    } else {
      const previousLook = grid.contains(focused) ? focused.closest("[data-look-id]")?.dataset.lookId : null;
      grid.replaceChildren(group("새로운 스타일", "look-group-new", result.looks.filter(item => !fromWardrobe(item))),
        group("내 옷으로 만든 코디", "look-group-wardrobe", result.looks.filter(fromWardrobe)));
      if (previousLook) controls.get(Number(previousLook))?.toggle.focus({ preventScroll: true });
    }
  }
  return { reset, render };
}
