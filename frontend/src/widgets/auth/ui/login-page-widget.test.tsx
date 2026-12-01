import { render, within } from "@testing-library/react";
import { renderToString } from "react-dom/server";
import { expect, it, vi } from "vitest";

import { LoginPageWidget } from "./login-page-widget";

vi.mock("next-auth/react", () => ({ signIn: vi.fn() }));
vi.mock("next/navigation", () => ({ useSearchParams: () => new URLSearchParams() }));

it("server-renders a POST form and enables submission after hydration", () => {
  const container = document.body.appendChild(document.createElement("div"));
  container.innerHTML = renderToString(<LoginPageWidget />);

  const submit = within(container).getByRole("button", { name: "login" });
  expect(submit.closest("form")).toHaveAttribute("method", "post");
  expect(submit).toBeDisabled();

  const view = render(<LoginPageWidget />, { container, hydrate: true });
  expect(view.getByRole("button", { name: "login" })).toBeEnabled();
});
