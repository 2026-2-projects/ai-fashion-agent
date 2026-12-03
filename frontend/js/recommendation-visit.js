const fieldNames = { place: "장소", date: "날짜", time: "시간" };

function calendarPresetSelected(form) {
  return form.elements.message.value.trim() === form.querySelector('[data-context="calendar"]').dataset.prompt;
}

export function syncVisitFields(form) {
  const weatherPrompt = form.querySelector('[data-context="weather"]').dataset.prompt;
  const weatherRequired = form.elements.include_weather.checked && form.elements.message.value.trim() === weatherPrompt;
  const notice = form.querySelector("#recommendation-visit-error");
  const calendarRequired = calendarPresetSelected(form);
  notice.hidden = true;
  notice.textContent = "";
  for (const name of Object.keys(fieldNames)) {
    const input = form.querySelector("#recommendation-" + name);
    const required = weatherRequired || (calendarRequired && name === "date");
    input.required = required;
    input.labels[0].querySelector(".optional-label").textContent = required ? "필수" : "선택";
    if (input.getAttribute("aria-errormessage") === notice.id) {
      input.removeAttribute("aria-invalid");
      input.removeAttribute("aria-errormessage");
    }
  }
}

export function isMissingVisitDetail(detail) {
  return (detail?.code === "missing_calendar_date" || detail?.code === "missing_weather_fields")
    && Array.isArray(detail.fields);
}

export function showMissingVisitFields(form, detail) {
  const fields = Object.keys(fieldNames);
  if (detail !== undefined && !isMissingVisitDetail(detail)) return false;
  const missing = detail === undefined
    ? fields.filter(name => {
        const input = form.querySelector("#recommendation-" + name);
        return input.required && !input.value.trim();
      })
    : fields.filter(name => detail.fields.includes(name));
  if (!missing.length) return false;

  const input = form.querySelector("#recommendation-" + missing[0]);
  const notice = form.querySelector("#recommendation-visit-error");
  const labels = missing.map(name => fieldNames[name]).join("·");
  const particle = missing.at(-1) === "time" ? "을" : "를";
  form.querySelector("#recommendation-options").open = true;
  input.after(notice);
  const isCalendar = detail ? detail.code === "missing_calendar_date" : calendarPresetSelected(form);
  notice.textContent = detail?.message || (isCalendar
    ? "참고할 일정의 날짜를 입력해 주세요."
    : `날씨를 반영하려면 ${labels}${particle} 입력해 주세요.`);
  notice.hidden = false;
  input.setAttribute("aria-invalid", "true");
  input.setAttribute("aria-errormessage", notice.id);
  input.focus();
  return true;
}
