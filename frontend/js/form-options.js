const folded = (value) => value.normalize("NFKC").trim().toLowerCase();

// Each option starts with its form value and display label, followed by any aliases.
function optionKey(options, value) {
  const key = folded(value);
  const match = options.find((names) => names.some((name) => folded(name) === key));
  return match ? match[0] : value;
}

export function formChoices(options, saved) {
  const selected = new Set(saved.map((value) => optionKey(options, value)));
  const labels = new Map(options.map(([key, label]) => [key, label]));
  for (const key of selected) {
    if (!labels.has(key)) labels.set(key, key || "빈 값");
  }
  return Array.from(labels, ([value, label]) => ({ value, label, checked: selected.has(value) }));
}

// Keep the spelling and order of saved choices, including aliases represented by one checkbox.
export function retainedValues(options, saved, checked) {
  const savedKeys = saved.map((value) => optionKey(options, value));
  return [
    ...saved.filter((_, index) => checked.includes(savedKeys[index])),
    ...checked.filter((key) => !savedKeys.includes(key)),
  ];
}

export function fillSelect(select, saved, choices) {
  select.querySelector("option[data-existing]")?.remove();
  select.querySelectorAll("option[data-saved-value]").forEach((option) => delete option.dataset.savedValue);
  const options = [...select.options];
  const value = saved ?? "";
  const key = optionKey(choices ?? options.map((option) => [option.value, option.text]), value);
  const match = options.find((option) => option.value === key);
  if (!match) {
    const custom = new Option(value, value);
    custom.dataset.existing = "true";
    select.add(custom);
  } else if (key !== value) {
    match.dataset.savedValue = value;
  }
  select.value = key;
}

export function selectedValue(select) {
  return select.selectedOptions[0]?.dataset.savedValue ?? select.value;
}
