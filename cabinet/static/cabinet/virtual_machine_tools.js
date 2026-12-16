const opener = document.querySelector("[data-show-ssh]");
const dialog = document.querySelector("[data-ssh-dialog]");

opener.addEventListener("click", () => {
    dialog.showModal();
    dialog.querySelector("input")?.select();
});

const powerDialog = document.querySelector("[data-power-dialog]");
const powerTitle = powerDialog.querySelector("[data-power-title]");
const powerResult = powerDialog.querySelector("[data-power-result]");
const powerForm = powerDialog.querySelector("[data-power-form]");
const closePower = powerDialog.querySelector("[data-power-close]");
const confirmPower = powerDialog.querySelector("[data-power-confirm]");
let sendingPower = false;
let displayedTask = null;

document.querySelectorAll("[data-power-action]").forEach(button => {
    button.addEventListener("click", () => {
        displayedTask = null;
        powerTitle.textContent = `${button.textContent.trim()} ВМ «${powerDialog.dataset.vmName}»?`;
        powerForm.elements.action.value = button.dataset.powerAction;
        powerResult.hidden = true;
        closePower.textContent = "Отмена";
        confirmPower.hidden = false;
        confirmPower.disabled = false;
        powerDialog.showModal();
        closePower.focus();
    });
});
closePower.addEventListener("click", () => powerDialog.close());
powerDialog.addEventListener("cancel", event => {
    if (sendingPower) {
        event.preventDefault();
    }
});

powerForm.addEventListener("submit", async event => {
    event.preventDefault();
    if (sendingPower || confirmPower.hidden) {
        return;
    }
    sendingPower = true;
    closePower.disabled = true;
    confirmPower.disabled = true;
    powerResult.hidden = false;
    powerResult.textContent = "Отправляем команду…";

    try {
        const response = await fetch(powerForm.getAttribute("action"), {
            method: "POST",
            body: new FormData(powerForm),
            headers: { Accept: "application/json" },
            redirect: "error",
            signal: AbortSignal.timeout(15000),
        });
        const { message, task } = await response.json();
        powerTitle.textContent = response.ok ? "Команда отправлена" : "Команда питания";
        powerResult.textContent = message;
        if (response.ok && task) {
            powerResult.textContent = "Proxmox принял команду. Ждём завершения…";
            displayedTask = task;
            watchPowerTask(task);
        }
    } catch {
        powerTitle.textContent = "Команда питания";
        powerResult.textContent = "Не удалось получить ответ. Проверь статус ВМ.";
    } finally {
        sendingPower = false;
        confirmPower.hidden = true;
        closePower.disabled = false;
        closePower.textContent = "Закрыть";
        closePower.focus();
    }
});

async function watchPowerTask(task) {
    const url = new URL(powerDialog.dataset.powerStatus, window.location.href);
    url.searchParams.set("task", task);
    const deadline = Date.now() + 180000;

    while (Date.now() < deadline) {
        await new Promise(resolve => window.setTimeout(resolve, 2000));
        try {
            const response = await fetch(url, {
                cache: "no-store",
                redirect: "error",
                signal: AbortSignal.timeout(5000),
            });
            if (response.status === 409) {
                const { message } = await response.json();
                showPowerResult(task, "Команда питания", message);
                return;
            }
            if (!response.ok) {
                continue;
            }
            const { state, message } = await response.json();
            if (state === "success" || state === "failed") {
                const title = state === "success" ? "Команда выполнена" : "Ошибка команды";
                showPowerResult(task, title, message);
                document.dispatchEvent(new Event("vm-power-finished"));
                return;
            }
        } catch {
            // Retry temporary connection failures until the deadline.
        }
    }

    showPowerResult(task, "Команда питания", "Пока не удалось подтвердить результат. Проверь состояние ВМ.");
}

function showPowerResult(task, title, message) {
    if (displayedTask === task) {
        powerTitle.textContent = title;
        powerResult.textContent = message;
    }
}

const domainDialog = document.querySelector("[data-domain-dialog]");
document.querySelector("[data-show-domain]")?.addEventListener("click", () => domainDialog.showModal());
domainDialog?.querySelector("[data-domain-close]").addEventListener("click", () => domainDialog.close());
