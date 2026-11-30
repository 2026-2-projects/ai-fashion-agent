const fieldNames = { place: "장소", date: "날짜", time: "시간" };

export function syncWeatherFields(form) {
  const weatherPrompt = form.querySelector('[data-context="weather"]').dataset.prompt;
  const required = form.elements.include_weather.checked && form.elements.message.value.trim() === weatherPrompt;
  const notice = form.querySelector("#recommendation-weather-error");
  notice.hidden = true;
  notice.textContent = "";
  for (const name of Object.keys(fieldNames)) {
    const input = form.querySelector("#recommendation-" + name);
    input.required = required;
    input.labels[0].querySelector(".optional-label").textContent = required ? "필수" : "선택";
    if (input.getAttribute("aria-errormessage") === notice.id) {
      input.removeAttribute("aria-invalid");
      input.removeAttribute("aria-errormessage");
    }
  }
}

export function showMissingWeather(form, detail) {
  const fields = Object.keys(fieldNames);
  if (detail !== undefined && (detail?.code !== "missing_weather_fields" || !Array.isArray(detail.fields))) return false;
  const missing = detail === undefined
    ? fields.filter(name => {
        const input = form.querySelector("#recommendation-" + name);
        return input.required && !input.value.trim();
      })
    : fields.filter(name => detail.fields.includes(name));
  if (!missing.length) return false;

  const input = form.querySelector("#recommendation-" + missing[0]);
  const notice = form.querySelector("#recommendation-weather-error");
  const labels = missing.map(name => fieldNames[name]).join("·");
  const particle = missing.at(-1) === "time" ? "을" : "를";
  form.querySelector("#recommendation-options").open = true;
  input.after(notice);
  notice.textContent = detail?.message || `날씨를 반영하려면 ${labels}${particle} 입력해 주세요.`;
  notice.hidden = false;
  input.setAttribute("aria-invalid", "true");
  input.setAttribute("aria-errormessage", notice.id);
  input.focus();
  return true;
}
