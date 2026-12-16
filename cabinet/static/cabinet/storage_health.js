const storagePanel = document.querySelector("[data-storage-url]");
async function refreshStorage() {
    try {
        if (!document.hidden && !storagePanel.contains(document.activeElement)) {
            const response = await fetch(storagePanel.dataset.storageUrl, {cache: "no-store", redirect: "error"});
            if (!response.ok) throw new Error();
            const html = await response.text();
            if (!storagePanel.contains(document.activeElement)) {
                const open = new Set([...storagePanel.querySelectorAll("details[open]")].map(item => item.dataset.key));
                storagePanel.innerHTML = html;
                for (const item of storagePanel.querySelectorAll("details")) item.open = open.has(item.dataset.key);
            }
        }
    } catch {
        const status = storagePanel.querySelector(".node-overview-heading small");
        if (status) status.textContent = "Не удалось обновить данные";
    }
    setTimeout(refreshStorage, 60000);
}
if (storagePanel) setTimeout(refreshStorage, 60000);
