const vmPanel = document.querySelector("[data-vm-live], [data-node-live]");

let refreshTimer;
let refreshing = false;
let refreshRequested = false;

async function refreshVirtualMachines() {
    window.clearTimeout(refreshTimer);
    if (refreshing) {
        refreshRequested = true;
        return;
    }
    refreshing = true;
    if (document.visibilityState !== "hidden" && !vmPanel.contains(document.activeElement)) {
        try {
            const response = await fetch(vmPanel.dataset.vmLive ?? vmPanel.dataset.nodeLive, { redirect: "error", cache: "no-store" });
            if (response.ok) {
                const snapshot = await response.text();
                if (!vmPanel.contains(document.activeElement)) {
                    vmPanel.innerHTML = snapshot;
                    if (vmPanel.hasAttribute("data-reload-after-change") && !vmPanel.querySelector("[data-vm-config-pending]")) {
                        window.location.reload();
                    }
                }
            }
        } catch {
            // Keep the last rendered data while the connection recovers.
        }
    }
    refreshing = false;
    refreshTimer = window.setTimeout(refreshVirtualMachines, refreshRequested ? 0 : 30000);
    refreshRequested = false;
}

if (vmPanel) {
    document.addEventListener("vm-power-finished", refreshVirtualMachines);
    refreshVirtualMachines();
}
