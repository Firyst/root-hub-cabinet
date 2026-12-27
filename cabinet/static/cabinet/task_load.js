const loadPanel = document.querySelector("[data-task-live]");
const loadPopup = document.querySelector("[data-task-load-popup]");

if (loadPanel && loadPopup) {
    let activeCell = null;

    const hidePopup = () => {
        loadPopup.hidden = true;
        activeCell = null;
    };

    const showPopup = (cell) => {
        const details = cell.querySelector(".task-load-details");
        if (!details) return;
        loadPopup.innerHTML = details.innerHTML;
        loadPopup.hidden = false;
        activeCell = cell;

        const rect = cell.getBoundingClientRect();
        const width = loadPopup.offsetWidth;
        const height = loadPopup.offsetHeight;
        let left = rect.left;
        let top = rect.bottom + 8;
        if (left + width > window.innerWidth - 8) left = window.innerWidth - width - 8;
        if (top + height > window.innerHeight - 8) top = rect.top - height - 8;
        loadPopup.style.left = `${Math.max(8, left)}px`;
        loadPopup.style.top = `${Math.max(8, top)}px`;
    };

    const cellFromEvent = (event) => event.target.closest("[data-load-cell]");

    loadPanel.addEventListener("pointerover", (event) => {
        const cell = cellFromEvent(event);
        if (cell) showPopup(cell);
    });
    loadPanel.addEventListener("pointerout", (event) => {
        const cell = cellFromEvent(event);
        if (cell && cell === activeCell && !cell.contains(event.relatedTarget)) hidePopup();
    });
    loadPanel.addEventListener("focusin", (event) => {
        const cell = cellFromEvent(event);
        if (cell) showPopup(cell);
    });
    loadPanel.addEventListener("focusout", (event) => {
        const cell = cellFromEvent(event);
        if (cell && cell === activeCell && !cell.contains(event.relatedTarget)) hidePopup();
    });
    window.addEventListener("scroll", hidePopup, { passive: true });

    // The live dashboard replaces its HTML every few seconds. Do not leave a
    // tooltip pointing to a cell that has just been removed.
    new MutationObserver(() => {
        if (activeCell && !activeCell.isConnected) hidePopup();
    }).observe(loadPanel, { childList: true, subtree: true });
}
