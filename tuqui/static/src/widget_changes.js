/** @odoo-module **/
import { onMounted, onWillUnmount } from "@odoo/owl";
import { _t } from "@web/core/l10n/translation";
import { registry } from "@web/core/registry";
import { useBus } from "@web/core/utils/hooks";
import { patch } from "@web/core/utils/patch";
import { FormController } from "@web/views/form/form_controller";
import { KanbanController } from "@web/views/kanban/kanban_controller";
import { ListController } from "@web/views/list/list_controller";
import { render } from "@web/owl2/utils";

/**
 * A Tuqui widget pasted in this backend writes to Odoo behind the page. It announces
 * each write as it lands (`tuqui:records-changed`: models, ids and field names, never
 * values), and this shows it where the person is looking, without reloading the page.
 * While they are editing nothing moves: the change waits for them to finish.
 */

const forms = new Set();
const lists = new Set();

const MARK = "o_tuqui_changed";
const MARK_MS = 1600;
const RETRY_MS = 500;
const LOAD_MS = 5000;

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const rendered = () => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)));

function track(set, controller) {
    onMounted(() => set.add(controller));
    onWillUnmount(() => set.delete(controller));
}

patch(FormController.prototype, {
    setup() {
        super.setup(...arguments);
        // What is typed and not yet in the record. `isDirty()` would put it there, half written.
        this.tuquiTyping = false;
        useBus(this.model.bus, "FIELD_IS_DIRTY", (ev) => (this.tuquiTyping = ev.detail));
        track(forms, this);
    },
});

for (const Controller of [ListController, KanbanController]) {
    patch(Controller.prototype, {
        setup() {
            super.setup(...arguments);
            track(lists, this);
        },
    });
}

const EDITORS = ".o_dialog, .o_selected_row, .o_kanban_quick_create, .o_quick_create_unfolded";

/** The signal is not always taken back, so it only counts while they are in the field. */
const isTyping = (form) => form.tuquiTyping && form.rootRef()?.contains(document.activeElement);

/** Whether reading the page again would lose something the person wrote. */
function isEditing() {
    return (
        Boolean(document.querySelector(EDITORS)) ||
        [...forms].some((form) => isTyping(form) || form.model.root.dirty)
    );
}

/** Whether it would lose the rows they ticked. */
function isSelecting() {
    return [...lists].some((list) => list.model.root.selection?.length);
}

const savedForms = () => [...forms].filter((form) => form.model.root.resId);

/** Whether the form shows any of these records: its own, or one its fields point to. */
function showsAny(form, changes) {
    const { resModel, resId, activeFields, fields } = form.model.root;
    const related = new Set(Object.keys(activeFields).map((name) => fields[name]?.relation));
    return changes.some(
        ({ model, ids, truncated }) =>
            (model === resModel && (truncated || ids.includes(resId))) || related.has(model)
    );
}

async function reload(controller) {
    const { model } = controller;
    await model.root.load();
    // An empty view shows sample records, and stays greyed out unless told they are real now.
    if (model.useSampleModel) {
        model.useSampleModel = false;
        render(controller, true);
    }
}

function isInView(el) {
    const box = el.getBoundingClientRect();
    const frame = el.closest(".o_content")?.getBoundingClientRect();
    return box.top >= (frame?.top ?? 0) && box.bottom <= (frame?.bottom ?? window.innerHeight);
}

/** Marks the fields that changed, if they can be seen: one in another tab is left alone. */
function mark(root, fields) {
    const changed = fields
        .flatMap((name) => [...root.querySelectorAll(`.o_field_widget[name="${CSS.escape(name)}"]`)])
        .filter((el) => el.offsetParent);
    if (changed.length && !changed.some(isInView)) {
        changed[0].scrollIntoView({ behavior: "smooth", block: "center" });
    }
    for (const el of changed) {
        el.classList.remove(MARK);
        void el.offsetWidth; // restarts the animation when the same field changes again
        el.classList.add(MARK);
        setTimeout(() => el.classList.remove(MARK), MARK_MS);
    }
}

export const widgetChangesService = {
    dependencies: ["action", "notification"],
    start(env, { action, notification }) {
        async function show(changes, waited) {
            const saved = savedForms();
            const shown = [...forms, ...lists].map((controller) => controller.props.resModel);
            const born = changes.find((change) => change.created && change.ids.length === 1);
            // Opened only from its own list and at once: otherwise it would take the person away.
            if (!waited && born && !saved.length && shown.length && shown.every((model) => model === born.model)) {
                // Not awaited: it never settles if the person goes somewhere else first.
                action.doAction({
                    type: "ir.actions.act_window",
                    res_model: born.model,
                    res_id: born.ids[0],
                    views: [[false, "form"]],
                });
                return;
            }
            const stale = [...saved.filter((form) => showsAny(form, changes)), ...lists];
            const loads = Promise.all(stale.map(reload));
            // Odoo leaves the calls of a page that was left pending for ever.
            await Promise.race([loads, sleep(LOAD_MS)]);
            await rendered();
            for (const form of saved) {
                const { resModel, resId } = form.model.root;
                const fields = changes
                    .filter((change) => change.model === resModel && change.ids.includes(resId))
                    .flatMap((change) => change.fields);
                const root = form.rootRef();
                if (fields.length && root) {
                    mark(root, fields);
                }
            }
        }

        let pending = [];
        let running = false;
        let waited = false;
        async function run() {
            if (running) {
                return;
            }
            running = true;
            let closeNotice = null;
            while (pending.length) {
                const editing = isEditing();
                waited ||= editing || isSelecting();
                if (editing) {
                    closeNotice ||= notification.add(
                        _t("The assistant made a change. Save or discard what you are editing to see it."),
                        { type: "info" }
                    );
                    await sleep(RETRY_MS);
                } else if (isSelecting()) {
                    await sleep(RETRY_MS);
                } else {
                    closeNotice?.();
                    closeNotice = null;
                    const changes = pending;
                    const late = waited;
                    pending = [];
                    waited = false;
                    try {
                        await show(changes, late);
                    } catch (error) {
                        // Not the person's problem: the data is saved, only the view is old.
                        console.warn("[tuqui] Could not show the change:", error);
                    }
                }
            }
            running = false;
        }

        window.addEventListener("tuqui:records-changed", (event) => {
            if (!savedForms().length && !lists.size) {
                return; // nothing here to refresh: the site's own `data-reload` decides
            }
            event.preventDefault();
            pending.push(...(event.detail?.changes || []));
            run();
        });
        window.addEventListener("tuqui:before-reload", (event) => {
            if (isEditing()) {
                event.preventDefault();
            }
        });
    },
};

registry.category("services").add("tuqui_widget_changes", widgetChangesService);
