// Use the device type for the reading flow. Viewport width only changes the
// number of columns, so rotating a phone or resizing a laptop keeps that flow.
function isPhone() {
  const ua = navigator.userAgent;
  if (/iPad|Tablet|Silk\//i.test(ua)) return false;
  if (/iPhone|iPod|Windows Phone|Android.*Mobile|Mobi\//i.test(ua)) return true;
  const shortSide = Math.min(screen.width, screen.height);
  // Some Android tablets expose a mobile client hint even with a tablet UA.
  if (/Android/i.test(ua) && shortSide >= 600) return false;
  if (navigator.userAgentData?.mobile) return true;
  // Desktop-mode mobile browsers may identify themselves as a Mac or Linux PC.
  // The short side of the screen is stable when rotating or resizing the window.
  return navigator.maxTouchPoints > 1 && /Macintosh|Linux/i.test(ua)
    && shortSide > 0 && shortSide < 600;
}

function visitSummary(visit, result) {
  const date = visit?.date ? visit.date.split("-") : null;
  const day = date ? Number(date[0]) + "년 " + Number(date[1]) + "월 " + Number(date[2]) + "일" : "";
  const when = [day, visit?.time].filter(Boolean).join(" ");
  const parts = [visit?.place, when];
  if (result.called_tools.includes("get_weather") && !result.weather_notice) parts.push("날씨 반영");
  if (result.called_tools.includes("get_calendar_events")) parts.push("일정 조회");
  return parts.filter(Boolean).join(" · ");
}

export function createRecommendationLayout(page) {
  if (isPhone()) return { wide: false, reset() {}, closeEditor() {}, setResult() {}, setLocked() {} };

  const form = page.querySelector("#recommendation-form");
  const formNext = form.nextElementSibling;
  const fields = form.querySelector("#recommendation-fields");
  const heading = page.querySelector("#recommendation-results-heading");
  const bar = document.createElement("div");
  bar.id = "recommendation-request-summary";
  bar.hidden = true;
  const summary = document.createElement("p");
  summary.id = "recommendation-visit-summary";
  const edit = document.createElement("button");
  edit.id = "recommendation-edit-request";
  edit.type = "button";
  edit.className = "button secondary-button";
  edit.setAttribute("aria-controls", fields.id);
  bar.append(summary, edit);
  heading.after(bar);
  page.classList.add("cm-wide-recommendation");
  let resultId = null;

  function setEditing(open) {
    page.classList.toggle("cm-editing-request", open);
    fields.hidden = Boolean(resultId && !open);
    edit.setAttribute("aria-expanded", String(open));
    edit.textContent = open ? "조건 접기" : "요청 조건 수정";
  }

  function closeEditor() {
    if (!resultId || fields.hidden) return;
    setEditing(false);
    page.dispatchEvent(new Event("recommendation:editor-closed"));
  }

  edit.addEventListener("click", () => {
    if (fields.hidden) {
      setEditing(true);
      form.querySelector("#recommendation-prompt").focus();
    } else {
      closeEditor();
    }
  });

  function reset() {
    resultId = null;
    setEditing(false);
    bar.hidden = true;
    summary.textContent = "";
    page.classList.remove("cm-has-results");
    if (form.parentElement !== formNext.parentElement) formNext.before(form);
  }

  function setResult(result, visit) {
    if (!result) { reset(); return; }
    if (resultId !== result.recommendation_id) {
      resultId = result.recommendation_id;
      bar.after(form);
      page.classList.add("cm-has-results");
      bar.hidden = false;
      setEditing(false);
    }
    summary.textContent = visitSummary(visit, result);
    summary.hidden = !summary.textContent;
  }
  return { wide: true, setResult, reset, closeEditor, setLocked(disabled) { edit.disabled = disabled; } };
}
