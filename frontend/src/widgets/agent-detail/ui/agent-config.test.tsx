import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";
import {
  AGENT_REGISTRY,
  updateAgentPromptConfig,
  useAgentPromptConfig,
  type AgentPromptConfig,
} from "@/entities/agent";
import { AgentConfig } from "./agent-config";

vi.mock("@/entities/agent", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/entities/agent")>(),
  updateAgentPromptConfig: vi.fn(),
  useAgentPromptConfig: vi.fn(),
}));

it.each([
  { localPrompt: "Unsaved prompt", refreshedPrompt: "Updated prompt", dirty: true },
  { localPrompt: "", refreshedPrompt: "", dirty: false },
  { localPrompt: "", refreshedPrompt: "Remote prompt", dirty: true },
  { localPrompt: "Local prompt", refreshedPrompt: "", dirty: true },
  { localPrompt: "Converged prompt", refreshedPrompt: "Converged prompt", dirty: false },
])("keeps local prompt $localPrompt when refreshed to $refreshedPrompt", async ({
  localPrompt,
  refreshedPrompt,
  dirty,
}) => {
  const user = userEvent.setup();
  vi.mocked(updateAgentPromptConfig).mockClear();
  const saved: AgentPromptConfig = {
    company_id: "cmp_wisdoverse_cell",
    agent_id: "requirement-manager",
    system_prompt: "Original prompt",
    updated_by: null,
    metadata: {},
    created_at: null,
    updated_at: null,
  };
  const query = {
    data: saved,
    error: undefined,
    isLoading: false,
    isValidating: false,
    mutate: vi.fn(),
  };
  vi.mocked(useAgentPromptConfig).mockReturnValue(query);
  const meta = AGENT_REGISTRY["requirement-manager"];
  const { rerender } = render(<AgentConfig agentMeta={meta} />);
  expect(screen.getByLabelText("systemPrompt")).toHaveValue("Original prompt");
  expect(screen.getByRole("button", { name: "promptSave" })).toBeDisabled();

  await user.clear(screen.getByLabelText("systemPrompt"));
  if (localPrompt) await user.type(screen.getByLabelText("systemPrompt"), localPrompt);
  vi.mocked(useAgentPromptConfig).mockReturnValue({
    ...query,
    data: { ...saved, system_prompt: refreshedPrompt },
  });
  rerender(<AgentConfig agentMeta={meta} />);
  expect(screen.getByLabelText("systemPrompt")).toHaveValue(localPrompt);
  expect(screen.getByRole("button", { name: "promptSave" })).toHaveProperty("disabled", !dirty);
  expect(screen.getByRole("button", { name: "promptReset" })).toHaveProperty("disabled", !dirty);
  if (dirty) {
    await user.click(screen.getByRole("button", { name: "promptReset" }));
    expect(screen.getByLabelText("systemPrompt")).toHaveValue(refreshedPrompt);
    expect(screen.getByRole("button", { name: "promptSave" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "promptReset" })).toBeDisabled();
  }
  expect(updateAgentPromptConfig).not.toHaveBeenCalled();
});
