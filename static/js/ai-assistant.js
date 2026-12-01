document.addEventListener("DOMContentLoaded", () => {
    const form = document.querySelector("[data-ai-composer]");
    const textarea = form?.querySelector("textarea");
    if (!form || !textarea) return;

    const status = form.querySelector("[data-ai-status]");
    const error = form.querySelector("[data-ai-error]");
    const submit = form.querySelector('button[type="submit"]');
    const conversation = document.querySelector("[data-ai-conversation]");
    const characterCount = form.querySelector("[data-ai-character-count]");
    const welcome = document.querySelector("[data-ai-welcome]");

    const resizeInput = () => {
        textarea.style.height = "auto";
        textarea.style.height = `${Math.min(textarea.scrollHeight, 180)}px`;
    };

    textarea.addEventListener("input", resizeInput);
    textarea.addEventListener("input", () => {
        if (characterCount) characterCount.textContent = `${textarea.value.length} / 500`;
    });
    resizeInput();

    document.querySelectorAll("[data-ai-prompt]").forEach((button) => {
        button.addEventListener("click", () => {
            textarea.value = button.dataset.aiPrompt || "";
            if (characterCount) characterCount.textContent = `${textarea.value.length} / 1000`;
            textarea.focus();
            resizeInput();
        });
    });

    textarea.addEventListener("keydown", (event) => {
        if (event.key === "Enter" && !event.shiftKey) {
            event.preventDefault();
            form.requestSubmit();
        }
    });

    const addMessage = (text, isUser = false, basedOn = null) => {
        if (!conversation) return;
        const article = document.createElement("article");
        article.className = `ai-message${isUser ? " ai-message-user" : ""}`;
        if (!isUser) {
            const avatar = document.createElement("span");
            avatar.className = "ai-message-avatar ai-assistant-mark";
            avatar.setAttribute("aria-hidden", "true");
            const icon = document.createElement("i");
            icon.className = "fa-solid fa-sparkles";
            avatar.append(icon);
            article.append(avatar);
        }
        const content = document.createElement("div");
        content.className = "ai-message-content";
        const author = document.createElement("p");
        author.className = "ai-message-author";
        author.textContent = isUser ? "You" : "SmartBiz · Business analyst";
        const message = document.createElement("p");
        message.className = "ai-answer-text";
        message.textContent = text;
        content.append(author, message);
        if (!isUser && basedOn) {
            const footer = document.createElement("div");
            footer.className = "ai-based-on";
            const label = document.createElement("strong");
            label.textContent = "Based on: ";
            const details = document.createTextNode(`${basedOn.period} · ${basedOn.data} · `);
            const link = document.createElement("a");
            link.href = basedOn.report_url;
            link.textContent = "View the report";
            footer.append(label, details, link);
            content.append(footer);
        }
        article.append(content);
        conversation.append(article);
        if (welcome) welcome.hidden = true;
        conversation.scrollTop = conversation.scrollHeight;
    };

    form.addEventListener("submit", async (event) => {
        event.preventDefault();
        const question = textarea.value.trim();
        if (!question || !submit) return;

        if (error) {
            error.hidden = true;
            error.textContent = "";
        }
        addMessage(question, true);
        if (status) status.textContent = "Reviewing your business records…";
        submit.disabled = true;
        form.setAttribute("aria-busy", "true");

        try {
            const response = await fetch(form.action, {
                method: "POST",
                body: new FormData(form),
                credentials: "same-origin",
                headers: { Accept: "application/json" },
            });
            const result = await response.json();
            if (!response.ok) throw new Error(result.error || "Your question could not be answered.");
            addMessage(result.answer, false, result.based_on);
            textarea.value = "";
            if (characterCount) characterCount.textContent = "0 / 1000";
            resizeInput();
            if (status) status.textContent = "";
        } catch (requestError) {
            const message = requestError instanceof Error
                ? requestError.message
                : "The request failed. Please try again.";
            if (error) {
                error.textContent = message;
                error.hidden = false;
            }
            if (status) status.textContent = "";
        } finally {
            submit.disabled = false;
            form.removeAttribute("aria-busy");
            textarea.focus();
        }
    });
});
