// Loaded in <head>: marks that script works before the first paint, the rest waits for the page.
document.documentElement.classList.add('js');

document.addEventListener('DOMContentLoaded', () => {
  // Copy: the text comes from the block itself, so the page and the clipboard cannot differ.
  const said = document.getElementById('said');
  document.querySelectorAll('[data-copy]').forEach(button => {
    const label = button.querySelector('span'), first = label.textContent;
    const code = button.closest('.code').querySelector('code');
    let timer;
    button.addEventListener('click', async () => {
      try {
        await navigator.clipboard.writeText(code.textContent);
        label.textContent = 'Copied';
      } catch {
        // The browser refused: select the text, so that one key press or a long tap copies it.
        getSelection().selectAllChildren(code);
        label.textContent = 'Selected';
      }
      said.textContent = label.textContent;
      clearTimeout(timer);
      timer = setTimeout(() => { label.textContent = first; said.textContent = ''; }, 1600);
    });
  });

  // The books of the second block stand up once, when the block comes into view.
  if (matchMedia('(prefers-reduced-motion: reduce)').matches || !('IntersectionObserver' in window)) return;
  document.querySelectorAll('.case').forEach(shelf => {
    shelf.classList.add('wait');
    const eye = new IntersectionObserver(entries => {
      // A fast scroll can bring "not visible" and "visible" in one call: any visible entry counts.
      if (!entries.some(entry => entry.isIntersecting)) return;
      eye.disconnect();
      shelf.classList.replace('wait', 'play');
    }, { threshold: .25 });
    eye.observe(shelf);
  });
});
