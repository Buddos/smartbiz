document.querySelectorAll("[data-notifications]").forEach((container) => {
    const toggle = container.querySelector("[data-notifications-toggle]");
    const panel = container.querySelector("[data-notifications-panel]");
    const close = container.querySelector("[data-notifications-close]");
    const list = container.querySelector(".dashboard-notifications-list");
    const summary = container.querySelector("[data-notifications-summary]");
    const status = container.querySelector("[data-notifications-status]");
    const markAll = container.querySelector("[data-notifications-mark-all]");

    if (!toggle || !panel) return;

    const setOpen = (open) => {
        toggle.setAttribute("aria-expanded", String(open));
        panel.hidden = !open;
    };

    toggle.addEventListener("click", () => {
        setOpen(panel.hidden);
    });
    close?.addEventListener("click", () => setOpen(false));
    const csrfToken = () => {
        const match = document.cookie.match(/(?:^|; )csrftoken=([^;]+)/);
        return match ? decodeURIComponent(match[1]) : "";
    };
    const unreadCount = () => Number(
        container.querySelector(".dashboard-notifications-count")?.textContent || 0,
    );
    const updateSummary = (count) => {
        const badge = container.querySelector(".dashboard-notifications-count");
        if (count > 0) {
            if (badge) badge.textContent = String(count);
            toggle.setAttribute("aria-label", `Notifications, ${count} items need attention`);
            if (summary) summary.textContent = `${count} need attention`;
        } else {
            badge?.remove();
            toggle.setAttribute("aria-label", "Notifications");
            if (summary) summary.textContent = "You're all caught up";
            if (markAll) markAll.hidden = true;
        }
    };
    const showEmptyState = () => {
        if (!list || list.querySelector("[data-notification-item]")) return;
        const empty = document.createElement("p");
        empty.className = "dashboard-notifications-empty";
        empty.textContent = "No new notifications.";
        list.replaceChildren(empty);
    };
    const markRead = async (button, item) => {
        button.disabled = true;
        if (status) status.textContent = "";
        try {
            const response = await fetch(button.dataset.url, {
                method: "POST",
                credentials: "same-origin",
                headers: { "X-CSRFToken": csrfToken(), Accept: "application/json" },
            });
            if (!response.ok) throw new Error("Could not mark this notification as read.");
            item.remove();
            updateSummary(Math.max(0, unreadCount() - 1));
            showEmptyState();
        } catch (error) {
            button.disabled = false;
            if (status) status.textContent = error.message;
        }
    };
    container.querySelectorAll("[data-notification-mark-read]").forEach((button) => {
        const item = button.closest("[data-notification-item]");
        if (item) button.addEventListener("click", (event) => {
            event.stopPropagation();
            markRead(button, item);
        });
    });
    markAll?.addEventListener("click", async (event) => {
        event.stopPropagation();
        markAll.disabled = true;
        if (status) status.textContent = "";
        try {
            const response = await fetch(markAll.dataset.url, {
                method: "POST",
                credentials: "same-origin",
                headers: { "X-CSRFToken": csrfToken(), Accept: "application/json" },
            });
            if (!response.ok) throw new Error("Could not mark notifications as read.");
            list?.querySelectorAll("[data-notification-item]").forEach((item) => item.remove());
            updateSummary(0);
            showEmptyState();
        } catch (error) {
            if (status) status.textContent = error.message;
        } finally {
            markAll.disabled = false;
        }
    });
    document.addEventListener("click", (event) => {
        if (!container.contains(event.target)) setOpen(false);
    });
    document.addEventListener("keydown", (event) => {
        if (event.key === "Escape" && !panel.hidden) {
            setOpen(false);
            toggle.focus();
        }
    });
});
