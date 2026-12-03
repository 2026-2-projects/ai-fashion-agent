/** Conservative title-level filtering for unverified external shopping results.
 * Not image recognition. A visually incorrect product can still have a plausible title.
 * The original recommendation text remains visible even if its image is withheld.
 */
const normalize = text => String(text ?? "").normalize("NFKC").toLowerCase().replace(/[\s_\-/]+/g, " ");
const shirts = /셔츠|남방|(?:^|[^a-z])shirts?(?![a-z])|버튼\s*다운|버튼\s*업|button[\s-]?(?:down|up)/i;
const sneakers = /스니커|운동화|캔버스\s*(?:화|슈즈)|코트화|테니스화|러닝화|런닝화|독일군|sneaker|trainer|canvas\s+shoes?|high[\s-]?tops?|low[\s-]?tops?|하이[탑톱컷]|로우[탑톱컷]|척\s*(?:테일러|70)|chuck\s*(?:taylor|70)|(?:아디다스|adidas)\s*(?:삼바|samba)/i;
const topRules = [
  [/맨투맨|스웨트셔츠|스웻셔츠|sweatshirts?/i, /맨투맨|스웨트셔츠|스웻셔츠|sweatshirts?/i, /후드|hood/i],
  [/후드티|후디|hoodie/i, /후드|후디|hood/i, /집업|zip[\s-]?up/i],
  [/니트\s*베스트|knit\s*vest/i, /(?:니트|스웨터|knit|sweater)\s*(?:베스트|vest|조끼)/i, /셔츠|shirt/i],
  [/티셔츠|티\s?샤츠|반팔티|반소매티|(?:^|[^a-z])(?:t[\s-]?shirts?|tees?)(?![a-z])|반팔\s*$/i, /티셔츠|티\s?샤츠|반팔티|반소매티|(?:^|[^a-z])(?:t[\s-]?shirts?|tees?)(?![a-z])|반팔|반소매/i, /슬리브리스|민소매|sleeveless/i],
  [shirts, shirts, /티셔츠|티\s?샤츠|반팔티|반소매티|(?:^|[^a-z])(?:t[\s-]?shirts?|tees?)(?![a-z])|슬리브리스|민소매|sleeveless|스웨트셔츠|스웻셔츠|sweatshirt|shirt[\s-]?dress|\bdress\b(?![\s-]+shirts?\b)/i],
  [/니트|스웨터|sweater|knit/i, /니트|스웨터|knit|sweater|풀오버|pullover/i, /베스트|조끼|vest/i],
  [/./i, /셔츠|후드|후디|니트|스웨터|베스트|조끼|블라우스|맨투맨|탑|shirt|knit|vest|blouse|sweater|hoodie|\btop\b/i, null],
];
const shoeRules = [
  [/로퍼|loafer/i, /로퍼|loafer|드라이빙\s*슈즈|driving\s*shoes?/i, /운동화|스니커|sneaker|trainer|부츠|boots?|슬리퍼|샌들|sandal/i],
  [sneakers, sneakers, /로퍼|loafer|슬리퍼|slipper|샌들|sandal|부츠|\bboots?\b|구두|펌프스|pumps|하이힐/i],
  [/부츠|\bboots?\b/i, /부츠|\bboots?\b/i, /로퍼|스니커|sneaker|샌들/i],
  [/샌들|sandal/i, /샌들|sandal/i, /부츠|스니커|sneaker/i],
  [/./i, /스니커|운동화|캔버스\s*(?:화|슈즈)|코트화|테니스화|러닝화|런닝화|독일군|sneaker|trainer|canvas\s+shoes?|high[\s-]?tops?|low[\s-]?tops?|하이[탑톱컷]|로우[탑톱컷]|척\s*(?:테일러|70)|chuck\s*(?:taylor|70)|(?:아디다스|adidas)\s*(?:삼바|samba)|신발|슈즈|구두|로퍼|부츠|샌들|슬리퍼|shoes?|loafer|boots?|sandal/i, null],
];
const wrongProduct = {
  top: /옷걸이|행거|헹거|hanger|clothing rack|garment rack|카라핀|커프스\s*링크|cufflinks?|옷커버|의류커버|팬츠|바지|반바지|쇼츠|스커트|치마|원피스|신발|신발끈|스니커|재킷|자켓|\b(?:pants|shorts|trousers|jeans|skirt|shoes?|jacket)\b/i,
  shoes: /팬츠|바지|셔츠|재킷|자켓|양말|깔창|신발\s*끈|운동화\s*끈|슈\s*레이스|신발장|슈트리|신발\s*(?:가방|주머니|커버)|슈즈\s*백|풋커버|클리너|인솔|슈참|지비츠|\b(?:socks?|insoles?|shoe[\s-]?laces?|laces?|shoe[\s-]?(?:bag|cover|tree|charm|cleaner)s?|shirts?|pants|shorts)\b/i,
};
const garmentColors = [
  /블랙|검정|검은|black/i,
  /화이트|흰색|흰\s|하얀|white|ivory|아이보리/i,
  /차콜|charcoal|그레이|grey|gray|회색/i,
  /네이비|navy|인디고|indigo|블루|blue|청색|파랑/i,
  /베이지|beige|크림|cream/i,
  /브라운|brown|갈색/i,
  /올리브|olive|카키|khaki|그린|green|초록/i,
  /레드|\bred\b|빨강|빨간/i,
  /핑크|pink|분홍/i,
  /옐로우|yellow|노랑/i,
  /퍼플|purple|보라/i,
];
const shoeHeights = [
  /하이[탑톱컷]|high[\s-]?(?:tops?|cut)/i,
  /로우[탑톱컷]|low[\s-]?(?:tops?|cut)/i,
];
const shirtFits = [
  /와이드|루즈\s*핏|오버\s*(?:핏|사이즈)|wide|loose|oversiz/i,
  /스키니|슬림|skinny|slim/i,
];

function matchesGarment(name, title, slot) {
  if (wrongProduct[slot].test(title)) return false;
  const rules = slot === "top" ? topRules : shoeRules;
  const rule = rules.find(([requested]) => requested.test(name));
  if (!rule) return false;
  const [, accepted, rejected] = rule;
  if (!accepted.test(title) || rejected?.test(title)) return false;
  if (slot === "top") title = title.replace(/(?:와이드|wide)[\s-]*(?:칼라|카라|collar)/gi, "");
  return [garmentColors, slot === "shoes" ? shoeHeights : shirtFits].every(terms => {
    const requested = terms.filter(term => term.test(name));
    return !requested.length || !terms.some(term => term.test(title)) || requested.some(term => term.test(title));
  });
}
const groups = [
  { requested: /코트|coat/i, title: /코트|coat/i, wrong: /베스트|vest|셔츠|티셔츠|바지|팬츠|스니커즈|기타|guitar/i },
  { requested: /자켓|재킷|점퍼|블루종|패딩|바람막이|jacket|outer|아우터/i, title: /자켓|재킷|점퍼|블루종|패딩|바람막이|jacket|coat|outer|윈드브레이커|jumper/i, wrong: /기타|guitar|베이스|반바지|팬츠|셔츠|신발/i },
  { requested: /바지|팬츠|슬랙스|데님|청바지|조거|jogger|trousers|jeans|pants/i, title: /바지|팬츠|슬랙스|데님|청바지|조거|jogger|trousers|jeans|pants|denim/i, wrong: /반바지|하프\s*팬츠|쇼츠|shorts|bermuda|jorts|스커트|치마|skirt|원피스|dress|기타|guitar/i },
];
const colors = [
  [/블랙|검정|black/i,/블랙|검정|black/i],
  [/화이트|흰색|white|ivory|아이보리/i,/화이트|흰색|white|ivory|아이보리/i],
  [/차콜|charcoal|그레이|grey|gray|회색/i,/차콜|charcoal|그레이|grey|gray|회색/i],
  [/네이비|navy|인디고|indigo|블루|blue|청색/i,/네이비|navy|인디고|indigo|블루|blue|청색/i],
  [/베이지|beige|크림|cream/i,/베이지|beige|크림|cream/i],
  [/브라운|brown|갈색/i,/브라운|brown|갈색/i],
  [/올리브|olive|카키|khaki|그린|green/i,/올리브|olive|카키|khaki|그린|green/i],
];
/** @returns {boolean} false means 'do not show potentially mismatched image'. */
export function isPlausibleProductImage(name, title, slot) {
  if (typeof name !== "string" || !name.trim() || typeof title !== "string" || !title.trim()) return false;
  const n = normalize(name), t = normalize(title);
  if (/guitar|악기|기타\s*\(|전자기타|장난감|피규어|휴대폰|책|의자|가구|인테리어 소품|키링|식품|초콜릿|music man|stingray/i.test(t)) return false;
  if (slot === "top" || slot === "shoes") return matchesGarment(n, t, slot);
  const group = groups.find(g => g.requested.test(n));
  if (group && (!group.title.test(t) || group.wrong.test(t))) return false;
  if (!group && !/셔츠|티셔츠|코트|자켓|재킷|점퍼|니트|스웨터|조끼|베스트|팬츠|바지|슬랙스|데님|청바지|신발|운동화|스니커즈|로퍼|shirt|jacket|coat|pants|jeans|shoes|sneaker|knit|vest|tee\b/i.test(t)) return false;
  if ((/와이드|wide/i.test(n) && /슬림|스키니|skinny|slim\s?fit/i.test(t)) || (/롱|long/i.test(n) && /하프|shorts|반바지/i.test(t))) return false;
  if (slot === "bottom" && /상의|셔츠|티셔츠|재킷|아우터|스니커즈|신발/i.test(t) && !/팬츠|바지|슬랙스|데님|청바지|jeans|pants/i.test(t)) return false;
  // Reject an explicitly different color only when the source title also contains a known color.
  const expected = colors.find(([regex]) => regex.test(n));
  if (expected) {
    const titleHasColor = colors.some(([re]) => re.test(t));
    if (titleHasColor && !expected[1].test(t)) return false;
  }
  return true;
}
