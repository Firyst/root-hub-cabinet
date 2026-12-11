const cores = document.getElementById("cores");
const ram = document.getElementById("ram");
const storage = document.getElementById("storage");
const payPeriod = document.getElementById("pay_period");
const total = document.getElementById("price");
const totalDiscount = document.getElementById("discount");

function calculateTotal() {
    const price = Number(cores.value) * 50 + Number(ram.value) * 50
        + Number(storage.value) * 2.5 - 41;
    const coefficients = { 1: 1, 3: 11 / 12, 6: 10 / 12, 12: 9 / 12 };
    const discountedPrice = price * coefficients[payPeriod.value];
    const hasDiscount = price !== discountedPrice;

    total.textContent = price;
    total.style.textDecoration = hasDiscount ? "line-through" : "none";
    total.style.marginRight = hasDiscount ? "10px" : "0";
    totalDiscount.textContent = hasDiscount ? Math.trunc(discountedPrice) : "";
    totalDiscount.style.visibility = hasDiscount ? "visible" : "hidden";
}

for (const field of [cores, ram, storage, payPeriod]) {
    field.addEventListener("change", calculateTotal);
}

document.getElementById("submit-btn").addEventListener("click", () => {
    document.getElementById("order-status").textContent = "Приём заявок в локальной версии пока недоступен.";
});

calculateTotal();
