const panel = document.querySelector("[data-task-live]");

if (panel) {
    const refreshTaskPanel = async () => {
        if (document.visibilityState !== "hidden" && !panel.contains(document.activeElement)) {
            try {
                const response = await fetch(panel.dataset.taskLive, { redirect: "error", cache: "no-store" });
                if (response.ok) {
                    const html = await response.text();
                    if (!panel.contains(document.activeElement)) {
                        const attempts = new Map(Array.from(panel.querySelectorAll("[data-task-attempt]"),
                            (item) => [item.dataset.taskAttempt, item.open]));
                        panel.innerHTML = html;
                        for (const item of panel.querySelectorAll("[data-task-attempt]")) {
                            if (attempts.has(item.dataset.taskAttempt)) {
                                item.open = attempts.get(item.dataset.taskAttempt);
                            }
                        }
                    }
                }
            } catch {
                // Keep the last displayed snapshot while the connection recovers.
            }
        }
        window.setTimeout(refreshTaskPanel, 3000);
    };
    window.setTimeout(refreshTaskPanel, 3000);
}
