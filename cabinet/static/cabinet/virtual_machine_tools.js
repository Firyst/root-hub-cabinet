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

document.querySelectorAll("[data-power-action]").forEach(button => {
    button.addEventListener("click", () => {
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
        const { message } = await response.json();
        powerTitle.textContent = response.ok ? "Команда отправлена" : "Команда питания";
        powerResult.textContent = message;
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
