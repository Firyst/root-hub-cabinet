const deleteDialog = document.querySelector("[data-delete-dialog]");
const deleteInput = deleteDialog.querySelector("input[name=confirmation]");
const deleteButton = deleteDialog.querySelector("[data-delete-submit]");

document.querySelector("[data-show-delete]").addEventListener("click", () => {
    deleteInput.value = "";
    deleteButton.disabled = true;
    deleteDialog.showModal();
    deleteInput.focus();
});

deleteDialog.querySelector("[data-delete-cancel]").addEventListener("click", () => deleteDialog.close());
deleteInput.addEventListener("input", () => {
    deleteButton.disabled = deleteInput.value !== deleteInput.dataset.expected;
});
