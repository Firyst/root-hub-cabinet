const inviteForm = document.querySelector("[data-invite-open]");
const inviteToken = location.hash.slice(1);

if (inviteToken) {
    history.replaceState(null, "", location.pathname + location.search);
    document.querySelector("[data-invite-status]").textContent = "Проверяем приглашение…";
    inviteForm.elements.token.value = inviteToken;
    inviteForm.requestSubmit();
}
