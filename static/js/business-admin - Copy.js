(() => {
    const sidebar = document.querySelector("[data-admin-sidebar]");
    const toggle = document.querySelector("[data-admin-sidebar-toggle]");
    const scrim = document.querySelector("[data-admin-sidebar-scrim]");
    const closeButton = document.querySelector("[data-admin-sidebar-close]");
    const mobileViewport = window.matchMedia("(max-width: 700px)");

    if (!sidebar || !toggle || !scrim || !closeButton) return;

    function setOpen(open, returnFocus = false) {
        const isOpen = mobileViewport.matches && open;
        sidebar.classList.toggle("is-open", isOpen);
        sidebar.setAttribute("aria-hidden", String(mobileViewport.matches && !isOpen));
        toggle.setAttribute("aria-expanded", String(isOpen));
        scrim.hidden = !isOpen;
        document.body.classList.toggle("admin-sidebar-open", isOpen);

        if (isOpen) {
            closeButton.focus();
        } else if (returnFocus) {
            toggle.focus();
        }
    }

    toggle.addEventListener("click", () => {
        setOpen(toggle.getAttribute("aria-expanded") !== "true");
    });
    closeButton.addEventListener("click", () => setOpen(false, true));
    scrim.addEventListener("click", () => setOpen(false, true));
    sidebar.querySelectorAll("a").forEach((link) => {
        link.addEventListener("click", () => setOpen(false));
    });
    document.addEventListener("keydown", (event) => {
        if (event.key === "Escape" && toggle.getAttribute("aria-expanded") === "true") {
            setOpen(false, true);
        }
    });
    mobileViewport.addEventListener("change", () => setOpen(false));

    setOpen(false);
})();
