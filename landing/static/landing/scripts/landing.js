function updateBackground() {
    document.body.classList.toggle("is-scrolled", window.scrollY > 32);
}

updateBackground();
window.addEventListener("scroll", updateBackground, { passive: true });
window.addEventListener("pageshow", updateBackground);
