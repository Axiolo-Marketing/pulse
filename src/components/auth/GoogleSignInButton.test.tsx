import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { GoogleSignInButton } from "./GoogleSignInButton";

describe("GoogleSignInButton", () => {
  it("is named by its text only", () => {
    render(<GoogleSignInButton onClick={vi.fn()} />);
    expect(
      screen.getByRole("button", { name: "Continue with Google" }),
    ).toBeEnabled();
  });

  it("renders the decorative official logo", () => {
    const { container } = render(<GoogleSignInButton onClick={vi.fn()} />);
    const img = container.querySelector("img");
    expect(img).not.toBeNull();
    expect(img).toHaveAttribute("alt", "");
    expect(img).toHaveAttribute("aria-hidden", "true");
    expect(img?.getAttribute("src")).toMatch(/brand\/google-g\.png$/);
  });

  it("calls onClick when clicked", () => {
    const onClick = vi.fn();
    render(<GoogleSignInButton onClick={onClick} />);
    fireEvent.click(screen.getByRole("button"));
    expect(onClick).toHaveBeenCalledTimes(1);
  });

  it.each([
    ["disabled", { disabled: true }],
    ["busy", { busy: true }],
  ])("is inert when %s", (_label, props) => {
    const onClick = vi.fn();
    render(<GoogleSignInButton onClick={onClick} {...props} />);
    const button = screen.getByRole("button", {
      name: /continue with google/i,
    });
    expect(button).toBeDisabled();
    fireEvent.click(button);
    expect(onClick).not.toHaveBeenCalled();
  });

  it("shows a spinner and aria-busy only when busy", () => {
    const { rerender } = render(<GoogleSignInButton onClick={vi.fn()} />);
    expect(screen.getByRole("button")).not.toHaveAttribute("aria-busy");
    expect(screen.queryByTestId("google-signin-spinner")).toBeNull();
    rerender(<GoogleSignInButton onClick={vi.fn()} busy />);
    expect(screen.getByRole("button")).toHaveAttribute("aria-busy", "true");
    expect(screen.getByTestId("google-signin-spinner")).toBeInTheDocument();
  });
});
