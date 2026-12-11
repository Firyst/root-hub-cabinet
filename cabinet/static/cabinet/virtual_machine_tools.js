const opener = document.querySelector("[data-show-ssh]");
const dialog = document.querySelector("[data-ssh-dialog]");

opener.addEventListener("click", () => {
    dialog.showModal();
    dialog.querySelector("input")?.select();
});
