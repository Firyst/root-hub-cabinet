const rows = document.querySelector("#connections");
const add = document.querySelector("#add-connection");
function initConnection(row) {
    const kind = row.querySelector("select");
    const address = row.querySelector("[name=address]");
    function update() {
        const tcp = kind.value === "tcp";
        row.querySelector("[data-label]").textContent = tcp ? "Входящий порт" : "Поддомен";
        address.placeholder = tcp ? "41011–41019" : "demo.root-hub.ru";
        address.inputMode = tcp ? "numeric" : "text";
        address.maxLength = tcp ? 5 : 75;
        address.pattern = tcp ? "4101[1-9]" : ".+";
    }
    kind.onchange = () => { address.value = ""; update(); };
    row.querySelector("[data-remove]").onclick = () => { row.remove(); add.disabled = false; };
    update();
    add.disabled = rows.children.length >= 5;
}
for (const row of rows.children) initConnection(row);
add.onclick = () => {
    if (rows.children.length >= 5) return;
    rows.append(document.querySelector("#connection-template").content.cloneNode(true));
    initConnection(rows.lastElementChild);
    rows.lastElementChild.querySelector("select").focus();
};
