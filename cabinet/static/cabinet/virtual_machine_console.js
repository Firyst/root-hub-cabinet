import RFB from "./novnc/core/rfb.js";

const screen = document.querySelector("[data-console-screen]");
const status = document.querySelector("[data-console-status]");
const url = new URL(screen.dataset.wsPath, window.location.href);
url.protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
const socket = new WebSocket(url);
let connected = false;

socket.addEventListener("message", (event) => {
    const connection = JSON.parse(event.data);
    if (connection.error) {
        status.textContent = connection.error;
        return;
    }
    const viewer = new RFB(screen, socket, { credentials: { password: connection.password } });
    viewer.scaleViewport = true;
    viewer.addEventListener("connect", () => {
        connected = true;
        status.textContent = "Консоль подключена";
    });
    viewer.addEventListener("disconnect", () => {
        status.textContent = connected ? "Консоль отключена." : "Не удалось подключить консоль.";
    });
}, { once: true });

socket.addEventListener("close", () => {
    if (status.textContent === "Подключаемся…") {
        status.textContent = "Не удалось подключить консоль.";
    }
});
window.addEventListener("pagehide", () => socket.close());
