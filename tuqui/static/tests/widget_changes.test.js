/** @odoo-module **/
import { expect, test, waitFor } from "@odoo/hoot";
import { queryAllTexts, queryFirst } from "@odoo/hoot-dom";
import { advanceTime, animationFrame } from "@odoo/hoot-mock";
import {
    contains,
    defineModels,
    fields,
    mockService,
    models,
    mountView,
    MockServer,
    mountWithCleanup,
    onRpc,
    webModels,
} from "@web/../tests/web_test_helpers";

class Integration extends models.Model {
    _name = "integrator.integration";

    name = fields.Char();
    note = fields.Char();

    _records = [
        { id: 1, name: "Shop", note: "old" },
        { id: 2, name: "Other", note: "old" },
    ];
}

defineModels([...Object.values(webModels), Integration]);

const FORM = `
    <form>
        <field name="name"/>
        <notebook>
            <page string="One"><field name="note"/></page>
            <page string="Two"><field name="display_name"/></page>
        </notebook>
    </form>`;

const mountForm = (props = {}) =>
    mountView({ type: "form", resModel: "integrator.integration", resId: 1, arch: FORM, ...props });

/** What the widget's loader dispatches after the agent wrote `values` on a record. */
function agentWrites(id, values, change = {}) {
    MockServer.env["integrator.integration"].write([id], values);
    const event = new CustomEvent("tuqui:records-changed", {
        cancelable: true,
        detail: {
            changes: [
                { model: "integrator.integration", ids: [id], fields: Object.keys(values), created: false, ...change },
            ],
        },
    });
    window.dispatchEvent(event);
    return event;
}

test("an open form shows the change and marks only the field that changed", async () => {
    await mountForm();
    const event = agentWrites(1, { note: "new" });
    await waitFor(".o_field_widget[name=note].o_tuqui_changed");
    expect(".o_field_widget[name=note] input").toHaveValue("new");
    expect(".o_field_widget[name=name]").not.toHaveClass("o_tuqui_changed");
    expect(event.defaultPrevented).toBe(true);
});

test("a change on another record marks nothing", async () => {
    await mountForm();
    agentWrites(2, { note: "new" });
    await animationFrame();
    await animationFrame();
    await animationFrame();
    expect(".o_tuqui_changed").toHaveCount(0);
});

test("what the person has not saved stays, and discarding it shows the change", async () => {
    await mountForm();
    await contains(".o_field_widget[name=name] input").edit("Typing", { confirm: false });
    agentWrites(1, { note: "new" });
    await waitFor(".o_notification");
    expect(".o_notification").toHaveText(/Save or discard/);
    await advanceTime(2000);
    expect(".o_field_widget[name=name] input").toHaveValue("Typing");
    expect(".o_field_widget[name=note] input").toHaveValue("old");

    await contains(".o_form_button_cancel").click();
    await advanceTime(1000);
    await waitFor(".o_field_widget[name=note].o_tuqui_changed");
    expect(".o_field_widget[name=note] input").toHaveValue("new");
    expect(".o_field_widget[name=name] input").toHaveValue("Shop");
});

test("a value half typed is not put in the record", async () => {
    onRpc("onchange", () => expect.step("onchange"));
    await mountForm();
    await contains(".o_field_widget[name=name] input").edit("Ty", { confirm: false });
    agentWrites(1, { note: "new" });
    await advanceTime(2000);
    expect.verifySteps([]);
});

// No row selectors on mobile.
test.tags("desktop");
test("a list keeps its page, and waits while there are rows ticked", async () => {
    await mountView({
        type: "list",
        resModel: "integrator.integration",
        arch: `<list limit="1"><field name="name"/><field name="note"/></list>`,
    });
    await contains(".o_pager_next").click();
    expect(queryAllTexts(".o_data_cell")).toEqual(["Other", "old"]);
    await contains(".o_data_row .o_list_record_selector input").click();
    agentWrites(2, { note: "new" });
    await advanceTime(2000);
    expect(".o_data_row_selected").toHaveCount(1);
    expect(queryAllTexts(".o_data_cell")).toEqual(["Other", "old"]);

    await contains(".o_data_row .o_list_record_selector input").click();
    await advanceTime(1000);
    await waitFor(".o_data_cell:contains(new)");
    expect(queryAllTexts(".o_data_cell")).toEqual(["Other", "new"]);
});

test("a field typed back to the same value does not stop the refresh", async () => {
    await mountForm();
    await contains(".o_field_widget[name=name] input").edit("Shop ", { confirm: false });
    await contains(".o_field_widget[name=name] input").edit("Shop", { confirm: "blur" });
    agentWrites(1, { note: "new" });
    await advanceTime(1000);
    await waitFor(".o_field_widget[name=note].o_tuqui_changed");
    expect(".o_notification").toHaveCount(0);
});

test("a form is not read again for a record it does not show", async () => {
    onRpc("web_read", () => expect.step("read"));
    await mountForm();
    expect.verifySteps(["read"]);
    agentWrites(2, { note: "new" });
    await advanceTime(1000);
    expect.verifySteps([]);
});

// No row selectors on mobile.
test.tags("desktop");
test("a record created while the person was busy is not opened later", async () => {
    const opened = [];
    mockService("action", { doAction: (action) => opened.push(action.res_id) });
    await mountView({
        type: "list",
        resModel: "integrator.integration",
        arch: `<list><field name="note"/></list>`,
    });
    await contains(".o_data_row:eq(0) .o_list_record_selector input").click();
    agentWrites(2, { note: "born" }, { created: true });
    await advanceTime(1000);
    await contains(".o_data_row:eq(0) .o_list_record_selector input").click();
    await advanceTime(1000);
    await waitFor(".o_data_cell:contains(born)");
    expect(opened).toEqual([]);
});

test("the site's reload waits while the person is editing", async () => {
    await mountForm();
    const ask = () => {
        const event = new CustomEvent("tuqui:before-reload", { cancelable: true });
        window.dispatchEvent(event);
        return event.defaultPrevented;
    };
    expect(ask()).toBe(false);
    await contains(".o_field_widget[name=name] input").edit("Typing", { confirm: false });
    expect(ask()).toBe(true);
});

test("with no view to refresh, the event is left to the site", async () => {
    await mountWithCleanup(`<div/>`);
    expect(agentWrites(1, { note: "new" }).defaultPrevented).toBe(false);
});

test("a list reads its records again", async () => {
    await mountView({
        type: "list",
        resModel: "integrator.integration",
        arch: `<list><field name="note"/></list>`,
    });
    agentWrites(2, { note: "new" });
    await waitFor(".o_data_cell:contains(new)");
    expect(queryAllTexts(".o_data_cell")).toEqual(["old", "new"]);
});

test("a record the agent created opens from its own list, not from a saved form", async () => {
    const opened = [];
    mockService("action", { doAction: (action) => opened.push(action.res_id) });
    await mountView({
        type: "list",
        resModel: "integrator.integration",
        arch: `<list><field name="note"/></list>`,
    });
    agentWrites(2, { note: "born" }, { created: true });
    await animationFrame();
    await animationFrame();
    expect(opened).toEqual([2]);
});

test("a record the agent created does not take the person out of a form", async () => {
    const opened = [];
    mockService("action", { doAction: (action) => opened.push(action.res_id) });
    await mountForm();
    agentWrites(2, { note: "born" }, { created: true });
    await animationFrame();
    await animationFrame();
    await animationFrame();
    expect(opened).toEqual([]);
    expect(queryFirst(".o_form_view")).not.toBe(null);
});
