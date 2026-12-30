import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent, { PointerEventsCheckLevel } from "@testing-library/user-event";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";

import { AgentCreateDialog } from "./agent-definition-dialog";

beforeAll(() => {
  Element.prototype.scrollIntoView = Element.prototype.scrollIntoView ?? (() => {});
  Element.prototype.hasPointerCapture = Element.prototype.hasPointerCapture ?? (() => false);
  Element.prototype.releasePointerCapture = Element.prototype.releasePointerCapture ?? (() => {});
});

afterEach(() => vi.unstubAllGlobals());

const userOptions = { delay: null, skipHover: true, pointerEventsCheck: PointerEventsCheckLevel.Never };

describe("AgentCreateDialog", () => {
  it("fills organization-role defaults from a role template", async () => {
    const user = userEvent.setup(userOptions);

    render(<AgentCreateDialog availableAgents={[]} />);

    fireEvent.click(screen.getByRole("button", { name: "createAgent" }));
    expect(screen.getByText("operatorBasics")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "showAdvanced" })).toBeInTheDocument();
    await user.click(screen.getByRole("combobox", { name: "roleTemplate" }));
    await user.click(await screen.findByRole("option", { name: "CTO" }));
    fireEvent.click(screen.getByRole("button", { name: "showAdvanced" }));

    expect(screen.getByLabelText("agentName")).toHaveValue("CTO");
    expect(screen.getByLabelText("agentId")).toHaveValue("cto");
    expect(screen.getByLabelText("titleField")).toHaveValue("Chief Technology Officer");
    expect(screen.getByLabelText("contextSources")).toHaveValue("control_plane");
    expect(document.getElementById("agent-execution-permissions")).toHaveValue("");
    expect(document.getElementById("agent-execution-max-cost")).toBeRequired();
    expect(screen.getByText("work.execute, adapter:http, tool:wakeup")).toBeInTheDocument();
  }, 45_000);

  it("selects the Chat role with its suggested title and domain", async () => {
    const user = userEvent.setup(userOptions);
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValueOnce(Response.json({}));
    vi.stubGlobal("fetch", fetchMock);
    render(<AgentCreateDialog availableAgents={[]} />);

    fireEvent.click(screen.getByRole("button", { name: "createAgent" }));
    fireEvent.change(screen.getByLabelText("agentName"), { target: { value: "Chat operator" } });
    await user.click(screen.getByRole("combobox", { name: "role" }));
    await user.click(await screen.findByRole("option", { name: "agentRoles.chat-agent" }));
    expect(screen.getByLabelText("titleField")).toHaveValue("Chat Runtime Agent");
    expect(screen.getByRole("combobox", { name: "domain" })).toHaveTextContent("domainLabels.operations");
    await user.click(screen.getByRole("button", { name: "save" }));

    expect(fetchMock).toHaveBeenCalledExactlyOnceWith(
      "/api/operator/control-plane/agents",
      expect.objectContaining({ method: "POST" }),
    );
    expect(JSON.parse(String(fetchMock.mock.calls[0][1]?.body))).toMatchObject({
      agent_id: "chat-operator",
      agent_kind: "organization_role",
      interaction_mode: "routed",
      role: "chat-agent",
      title: "Chat Runtime Agent",
      domain: "operations",
    });
  }, 45_000);

  it("opts in to recurring runs with a validated interval and role-wide approval", () => {
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValueOnce(Response.json({}));
    vi.stubGlobal("fetch", fetchMock);
    render(<AgentCreateDialog availableAgents={[]} />);

    fireEvent.click(screen.getByRole("button", { name: "createAgent" }));
    fireEvent.change(screen.getByLabelText("agentName"), { target: { value: "Recurring reviewer" } });
    fireEvent.click(screen.getByRole("button", { name: "showAdvanced" }));
    const optIn = screen.getByRole("checkbox", { name: "heartbeatEnabled" });
    expect(optIn).not.toBeChecked();
    expect(screen.queryByLabelText("heartbeatInterval")).not.toBeInTheDocument();
    fireEvent.click(optIn);
    const interval = screen.getByRole("spinbutton", { name: "heartbeatInterval" });
    expect(interval).toHaveValue(300);
    expect(interval).toHaveAttribute("min", "60");
    fireEvent.change(interval, { target: { value: "59" } });
    fireEvent.change(screen.getByLabelText("maxCostLabel"), { target: { value: "0" } });
    fireEvent.click(screen.getByRole("checkbox", { name: "approvalRequired" }));
    fireEvent.click(screen.getByRole("button", { name: "hideAdvanced" }));
    fireEvent.click(screen.getByRole("button", { name: "save" }));
    expect(fetchMock).not.toHaveBeenCalled();

    const reopenedInterval = screen.getByRole("spinbutton", { name: "heartbeatInterval" });
    fireEvent.change(reopenedInterval, { target: { value: "60" } });
    fireEvent.click(screen.getByRole("button", { name: "save" }));
    expect(fetchMock).toHaveBeenCalledOnce();
    expect(JSON.parse(String(fetchMock.mock.calls[0][1]?.body))).toMatchObject({
      agent_id: "recurring-reviewer",
      adapter_config: { heartbeat_enabled: true, heartbeat_interval_seconds: 60, max_cost_usd: 0 },
      escalation_policy: { approval_required: true },
    });
  }, 45_000);

  it("submits distinct values from definition fields", async () => {
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValueOnce(Response.json({}));
    vi.stubGlobal("fetch", fetchMock);
    render(<AgentCreateDialog availableAgents={[]} />);

    fireEvent.click(screen.getByText("createAgent", { selector: "button" }));
    fireEvent.click(screen.getByText("showAdvanced", { selector: "button" }));
    for (const [label, id, value] of [
      ["agentName", "name", "Reviewer"],
      ["titleField", "title", "Review Lead"],
      ["model", "model", "m"],
      ["baseUrl", "base-url", "https://review.example"],
      ["requestPath", "path", "/review"],
      ["workingDirectory", "cwd"],
      ["command", "command"],
      ["maxCostLabel", "execution-max-cost", "0"],
    ]) {
      const fieldId = `agent-${id}`;
      const field = document.getElementById(fieldId)!;
      expect(field).toBeInTheDocument();
      expect(document.querySelector(`label[for="${fieldId}"]`)).toHaveTextContent(label);
      if (value) fireEvent.change(field, { target: { value } });
    }
    for (const [label, id, value] of [
      ["capabilities", "capabilities", "design\n\n review "],
      ["responsibilities", "responsibilities", "approve changes"],
      ["contextSources", "context-sources"],
      ["subscribedEvents", "subscribed-events"],
      ["publishedEvents", "published-events"],
      ["promptTemplate", "prompt-template"],
    ]) {
      const fieldId = `agent-${id}`;
      const field = document.getElementById(fieldId)!;
      expect(field).toBeInTheDocument();
      expect(document.querySelector(`label[for="${fieldId}"]`)).toHaveTextContent(label);
      expect(field).toHaveAttribute("rows", "4");
      if (value) fireEvent.change(field, { target: { value } });
    }

    expect(document.getElementById("agent-context-sources")).toHaveAttribute(
      "placeholder", "control_plane\nfeishu\nopenproject\ngitlab\nagentforge\nevent_bus\nscratchpad",
    );

    await act(async () => { fireEvent.click(screen.getByText("save", { selector: "button" })); });

    expect(fetchMock).toHaveBeenCalledOnce();
    expect(JSON.parse(String(fetchMock.mock.calls[0][1]?.body))).toMatchObject({
      agent_id: "reviewer",
      display_name: "Reviewer",
      title: "Review Lead",
      capabilities: ["design", "review"],
      responsibilities: ["approve changes"],
      adapter_config: {
        model: "m",
        base_url: "https://review.example",
        path: "/review",
      },
    });
  });

  it("keeps a custom ID in a canceled draft and resets it after creation", async () => {
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValueOnce(Response.json({}));
    vi.stubGlobal("fetch", fetchMock);
    const onCreated = vi.fn();
    render(<AgentCreateDialog availableAgents={[]} onCreated={onCreated} />);
    const open = () => fireEvent.click(screen.getByRole("button", { name: "createAgent" }));

    open();
    fireEvent.change(screen.getByLabelText("agentName"), { target: { value: "Initial name" } });
    fireEvent.click(screen.getByRole("button", { name: "showAdvanced" }));
    const agentId = screen.getByLabelText("agentId");
    expect(agentId).toHaveValue("initial-name");
    fireEvent.change(agentId, { target: { value: "CUSTOM_ID" } });
    fireEvent.change(screen.getByLabelText("agentName"), { target: { value: "New name" } });
    expect(agentId).toHaveValue("custom_id");
    fireEvent.change(screen.getByLabelText("maxCostLabel"), { target: { value: "0" } });
    fireEvent.click(screen.getByRole("button", { name: "cancel" }));
    expect(fetchMock).not.toHaveBeenCalled();

    open();
    expect(screen.getByLabelText("agentName")).toHaveValue("New name");
    expect(screen.getByLabelText("agentId")).toHaveValue("custom_id");
    fireEvent.click(screen.getByRole("button", { name: "save" }));
    expect(fetchMock).toHaveBeenCalledOnce();
    expect(JSON.parse(String(fetchMock.mock.calls[0][1]?.body))).toMatchObject({
      agent_id: "custom_id",
      display_name: "New name",
    });
    await waitFor(() => expect(onCreated).toHaveBeenCalledOnce());

    open();
    expect(screen.getByLabelText("agentName")).toHaveValue("");
    expect(screen.getByRole("button", { name: "save" })).toBeDisabled();
  });

  it.each(
    ["automatic", "custom"].flatMap((identity) =>
      [0, 2].flatMap((reopens) =>
        ["accepted", "rejected"].map((firstSave) => ({ identity, reopens, firstSave })),
      ),
    ),
  )("keeps $identity IDs after $reopens reopens with first save $firstSave", async ({
    identity,
    reopens,
    firstSave,
  }) => {
    const fetchMock = vi.fn<typeof fetch>();
    if (firstSave === "rejected") {
      fetchMock.mockResolvedValueOnce(Response.json({}, { status: 503 }));
    }
    fetchMock.mockResolvedValueOnce(Response.json({}));
    vi.stubGlobal("fetch", fetchMock);
    const onCreated = vi.fn();
    render(<AgentCreateDialog availableAgents={[]} onCreated={onCreated} />);

    const getButton = (name: string) => screen.getByText(name, { selector: "button" });
    const click = (name: string) => fireEvent.click(getButton(name));
    const getField = (label: string) => {
      const field = screen.getByText<HTMLLabelElement>(label, { selector: "label" }).control;
      if (!field) throw new Error(`Missing control for ${label}`);
      return field;
    };
    const change = (label: string, value: string) =>
      fireEvent.change(getField(label), { target: { value } });
    const save = () =>
      act(async () => {
        click("save");
      });
    const expectDraft = (name: string, id: string) => {
      expect(getField("agentName")).toHaveValue(name);
      expect(getField("agentId")).toHaveValue(id);
    };
    const expectSubmission = (attempt: number, name: string, id: string) => {
      expect(fetchMock).toHaveBeenCalledTimes(attempt);
      expect(JSON.parse(String(fetchMock.mock.calls[attempt - 1][1]?.body))).toMatchObject({
        display_name: name,
        agent_id: id,
      });
    };

    click("createAgent");
    change("agentName", "Initial agent");
    click("showAdvanced");
    const customId = identity === "custom" ? "ops_17" : undefined;
    if (customId) change("agentId", "OPS_17");
    change("maxCostLabel", "0");

    for (let reopen = 0; reopen < reopens; reopen += 1) {
      click("cancel");
      click("createAgent");
      expectDraft("Initial agent", customId ?? "initial-agent");
    }
    expect(fetchMock).not.toHaveBeenCalled();

    change("agentName", "Renamed agent");
    await save();
    expectSubmission(1, "Renamed agent", customId ?? "renamed-agent");

    if (firstSave === "rejected") {
      expect(onCreated).not.toHaveBeenCalled();
      expectDraft("Renamed agent", customId ?? "renamed-agent");
      change("agentName", "Retried agent");
      await save();
      expectSubmission(2, "Retried agent", customId ?? "retried-agent");
    }
    expect(onCreated).toHaveBeenCalledOnce();

    click("createAgent");
    expect(getButton("save")).toBeDisabled();
    click("showAdvanced");
    expectDraft("", "");
    change("agentName", "Fresh agent");
    expectDraft("Fresh agent", "fresh-agent");
  }, 45_000);
});
