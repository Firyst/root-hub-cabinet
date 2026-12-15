const diskSize = document.querySelector('#machine-change-form [name="disk_mib"]');
diskSize?.addEventListener("change", () => {
    if (diskSize.validity.rangeUnderflow) {
        diskSize.value = diskSize.min;
    }
});
