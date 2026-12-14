() => {
  const elements = [];
  let idCounter = 1;
  const interactiveTags = document.querySelectorAll('a, button, input, select, textarea');

  interactiveTags.forEach((el) => {
    const rect = el.getBoundingClientRect();
    if (rect.width > 0 && rect.height > 0 && el.offsetParent !== null) {
      el.setAttribute('data-agent-id', idCounter);
      const text = (el.innerText || el.placeholder || el.value || el.ariaLabel || '').trim().slice(0, 60);
      elements.push({
        id: idCounter,
        tag: el.tagName.toLowerCase(),
        type: el.type || '',
        text: text
      });
      idCounter++;
    }
  });
  return elements;
}
