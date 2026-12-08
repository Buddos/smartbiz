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
    const csrf = form.querySelector('[name="csrfmiddlewaretoken"]')?.value || "";

    const resizeInput = () => {
        textarea.style.height = "auto";
        textarea.style.height = `${Math.min(textarea.scrollHeight, 180)}px`;
    };

    textarea.addEventListener("input", resizeInput);
    textarea.addEventListener("input", () => {
        if (characterCount) characterCount.textContent = `${textarea.value.length} / 1000`;
    });
    resizeInput();

    textarea.addEventListener("keydown", (event) => {
        if (event.key === "Enter" && !event.shiftKey) {
            event.preventDefault();
            form.requestSubmit();
        }
    });

    const appendButton = (container, label, onClick, className = "ai-button ai-button-quiet") => {
        const button = document.createElement("button");
        button.type = "button";
        button.className = className;
        button.textContent = label;
        button.addEventListener("click", onClick);
        container.append(button);
        return button;
    };

    const postCardAction = async (url, values, basedOn) => {
        if (status) status.textContent = "Applying your decision…";
        try {
            const body = new URLSearchParams({ ...values, csrfmiddlewaretoken: csrf });
            const response = await fetch(url, {
                method: "POST",
                body,
                credentials: "same-origin",
                headers: { Accept: "application/json" },
            });
            const result = await response.json();
            if (!response.ok) throw new Error(result.error || "That action could not be completed.");
            addMessage(result.answer, false, result.based_on || basedOn, result.card);
        } catch (requestError) {
            showError(requestError);
        } finally {
            if (status) status.textContent = "";
        }
    };

    const renderCard = (card, content, basedOn) => {
        if (!card || !content) return;
        const panel = document.createElement("section");
        panel.className = `ai-action-card ai-action-card-${card.type || "result"}`;
        panel.setAttribute("aria-label", "Action details");

        const heading = document.createElement("strong");
        heading.className = "ai-action-card-heading";
        heading.textContent = card.type === "confirmation"
            ? "Waiting for your approval"
            : card.type === "clarification"
                ? "Please clarify"
                : card.type === "shadow"
                    ? "Shadow mode — no changes made"
                    : card.type === "blocked"
                        ? "Action blocked"
                        : "Action details";
        const summary = document.createElement("p");
        summary.className = "ai-action-card-summary";
        summary.textContent = card.summary || card.question || "";
        panel.append(heading, summary);

        if (card.type === "clarification" && Array.isArray(card.options)) {
            const options = document.createElement("div");
            options.className = "ai-action-card-controls";
            card.options.forEach((option) => {
                appendButton(options, option, () => {
                    textarea.value = option;
                    if (characterCount) characterCount.textContent = `${textarea.value.length} / 1000`;
                    resizeInput();
                    textarea.focus();
                });
            });
            panel.append(options);
        }

        if (card.preview && Object.keys(card.preview).length) {
            const previewDetails = document.createElement("details");
            previewDetails.className = "ai-action-preview";
            const previewSummary = document.createElement("summary");
            previewSummary.textContent = "Exact changes and preview";
            const preview = document.createElement("pre");
            preview.textContent = JSON.stringify(card.preview, null, 2);
            previewDetails.append(previewSummary, preview);
            panel.append(previewDetails);
        }

        if (card.type === "confirmation" && card.can_approve && card.approval_id) {
            const controls = document.createElement("div");
            controls.className = "ai-action-card-controls";
            const template = form.dataset.aiApprovalUrlTemplate || "";
            const approvalUrl = (decision) => template
                .replace("00000000-0000-0000-0000-000000000000", card.approval_id)
                .replace("/approve/", `/${decision}/`);

            appendButton(controls, "Approve", () => {
                postCardAction(approvalUrl("approve"), { reason: "" }, basedOn);
            }, "ai-button ai-button-primary");

            const editDetails = document.createElement("details");
            editDetails.className = "ai-action-edit";
            const editSummary = document.createElement("summary");
            editSummary.textContent = "Edit before approval";
            const editParams = document.createElement("textarea");
            editParams.value = JSON.stringify(card.params || {}, null, 2);
            editParams.setAttribute("aria-label", "Edit action parameters as JSON");
            const saveEdit = document.createElement("button");
            saveEdit.type = "button";
            saveEdit.className = "ai-button ai-button-quiet";
            saveEdit.textContent = "Refresh preview";
            saveEdit.addEventListener("click", () => {
                let params;
                try {
                    params = JSON.parse(editParams.value);
                } catch {
                    showError(new Error("Enter valid JSON action parameters."));
                    return;
                }
                postCardAction(approvalUrl("edit"), {
                    params: JSON.stringify(params),
                }, basedOn);
            });
            editDetails.append(editSummary, editParams, saveEdit);
            controls.append(editDetails);

            appendButton(controls, "Reject", () => {
                const reason = window.prompt("Why are you rejecting this action?");
                if (!reason?.trim()) return;
                postCardAction(approvalUrl("reject"), { reason: reason.trim() }, basedOn);
            });
            panel.append(controls);
        } else if (card.type === "confirmation") {
            const roles = Array.isArray(card.approver_roles) ? card.approver_roles.join(", ") : "";
            const note = document.createElement("p");
            note.className = "ai-action-card-note";
            note.textContent = roles ? `Approval is restricted to: ${roles}.` : "An authorized approver must review this action.";
            panel.append(note);
        }

        if (card.type === "result" && card.can_undo && card.activity_id) {
            const template = form.dataset.aiUndoUrlTemplate || "";
            const undoUrl = template.replace(
                "00000000-0000-0000-0000-000000000000",
                card.activity_id,
            );
            const controls = document.createElement("div");
            controls.className = "ai-action-card-controls";
            appendButton(controls, "Undo", () => {
                postCardAction(undoUrl, {}, basedOn);
            });
            panel.append(controls);
        }
        content.append(panel);
    };

    const addMessage = (text, isUser = false, basedOn = null, card = null) => {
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
        author.textContent = isUser ? "You" : "SmartBiz · Business assistant";
        const message = document.createElement("p");
        message.className = "ai-answer-text";
        message.textContent = text;
        content.append(author, message);
        if (!isUser && basedOn) {
            const footer = document.createElement("div");
            footer.className = "ai-based-on";
            const label = document.createElement("strong");
            label.textContent = "Data observed: ";
            const details = document.createTextNode(
                `${basedOn.data || "No shop records accessed"} · ${basedOn.period || "Current"} · `,
            );
            footer.append(label, details);
            if (basedOn.report_url) {
                const link = document.createElement("a");
                link.href = basedOn.report_url;
                link.textContent = "View data";
                footer.append(link);
            }
            const transparency = document.createElement("details");
            const summary = document.createElement("summary");
            summary.textContent = "Method, confidence and limitations";
            const explanation = document.createElement("p");
            explanation.textContent = [
                basedOn.method,
                basedOn.confidence,
                basedOn.freshness ? `Fresh as of ${basedOn.freshness}` : "",
                basedOn.limitations,
            ].filter(Boolean).join(" ");
            transparency.append(summary, explanation);
            footer.append(transparency);
            content.append(footer);
        }
        article.append(content);
        conversation.append(article);
        renderCard(card, content, basedOn);
        if (welcome) welcome.hidden = true;
        article.scrollIntoView({ block: "nearest", behavior: "smooth" });
        return article;
    };

    const showError = (requestError) => {
        const message = requestError instanceof Error
            ? requestError.message
            : "The request failed. Please try again.";
        if (error) {
            error.textContent = message;
            error.hidden = false;
        }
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
        form.querySelector('[name="turn_id"]').value = crypto.randomUUID();

        try {
            const response = await fetch(form.action, {
                method: "POST",
                body: new FormData(form),
                credentials: "same-origin",
                headers: { Accept: "application/json" },
            });
            const result = await response.json();
            if (!response.ok) throw new Error(result.error || "Your question could not be answered.");
            addMessage(result.answer, false, result.based_on, result.card);
            textarea.value = "";
            if (characterCount) characterCount.textContent = "0 / 1000";
            resizeInput();
            if (status) status.textContent = "";
        } catch (requestError) {
            showError(requestError);
            if (status) status.textContent = "";
        } finally {
            submit.disabled = false;
            form.removeAttribute("aria-busy");
            textarea.focus();
        }
    });
});
