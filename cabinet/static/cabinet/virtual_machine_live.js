const vmPanel = document.querySelector("[data-vm-live]");

async function refreshVirtualMachines() {
    if (document.visibilityState !== "hidden" && !vmPanel.contains(document.activeElement)) {
        try {
            const response = await fetch(vmPanel.dataset.vmLive, { redirect: "error", cache: "no-store" });
            if (response.ok) {
                const snapshot = await response.text();
                if (!vmPanel.contains(document.activeElement)) {
                    vmPanel.innerHTML = snapshot;
                }
            }
        } catch {
            // Keep the last rendered data while the connection recovers.
        }
    }
    window.setTimeout(refreshVirtualMachines, 30000);
}

if (vmPanel) {
    refreshVirtualMachines();
}
