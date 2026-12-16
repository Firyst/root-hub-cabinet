const fileDialog = document.querySelector("#file-dialog");
if (fileDialog) {
    const form = fileDialog.querySelector("form");
    const fields = {mkdir: ["name"], upload: ["file"], url: ["source", "name"], model: ["source", "name"], remove: [], drop: []};
    document.querySelectorAll("[data-open]").forEach(button => button.addEventListener("click", () => {
        form.reset();
        const action = button.dataset.open;
        form.elements.namedItem("action").value = action;
        fileDialog.querySelector("h2").textContent = button.textContent;
        for (const group of form.querySelectorAll("[data-field]")) {
            const enabled = fields[action].includes(group.dataset.field);
            group.style.display = enabled ? "" : "none";
            group.querySelector("input").disabled = !enabled;
        }
        form.querySelector("[name=name]").required = action === "mkdir";
        form.querySelector('label[for=name]').textContent = action === "mkdir" ? "Название папки" :
            action === "url" ? "Имя файла (необязательно)" : "Папка модели (необязательно)";
        form.querySelector('label[for=source]').textContent = action === "model" ? "Автор/модель или ссылка Hugging Face" : "HTTPS-ссылка на файл";
        form.querySelector("[data-hint]").textContent = ({
            model: "Будут скачаны все файлы публичной модели, включая все варианты весов. Это может занять много места.",
            remove: "Удалить «" + button.dataset.name + "» со всем содержимым?",
            drop: "Удалить том «" + button.dataset.name + "»?",
        })[action] || "";
        if (action === "remove") {
            const name = form.querySelector("[name=name]");
            name.disabled = false;
            name.value = button.dataset.name;
        }
        fileDialog.showModal();
    }));
    fileDialog.querySelector("[data-close]").onclick = () => fileDialog.close();
}
if (document.querySelector("[data-refresh]")) setTimeout(() => location.reload(), 5000);
