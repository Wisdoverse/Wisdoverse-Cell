import { render, within } from "@testing-library/react";
import { renderToString } from "react-dom/server";
import { signIn } from "next-auth/react";
import { expect, it, vi } from "vitest";

import { LoginPageWidget } from "./login-page-widget";

vi.mock("next-auth/react", () => ({ signIn: vi.fn() }));
vi.mock("next/navigation", () => ({ useSearchParams: () => new URLSearchParams() }));

it.each([
  ["", ""],
  ["username-marker", ""],
  ["", "password-marker"],
  ["username-marker", "password-marker"],
])("preserves pre-hydration POST inputs in case %#", (username, password) => {
  const container = document.body.appendChild(document.createElement("div"));
  container.innerHTML = renderToString(<LoginPageWidget />);

  const usernameInput = within(container).getByRole<HTMLInputElement>("textbox", { name: "username" });
  const passwordInput = within(container).getByLabelText<HTMLInputElement>("password");
  usernameInput.value = username;
  passwordInput.value = password;

  const submit = within(container).getByRole("button", { name: "login" });
  expect(submit.closest("form")).toHaveAttribute("method", "post");
  expect(submit).toBeDisabled();

  const view = render(<LoginPageWidget />, { container, hydrate: true });
  expect(view.getByRole("button", { name: "login" })).toBeEnabled();
  expect(view.getByRole("textbox", { name: "username" })).toHaveValue(username);
  expect(view.getByLabelText("password")).toHaveValue(password);
  expect(signIn).not.toHaveBeenCalled();
});
