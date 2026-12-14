import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { ActivityStep } from "@/components/thread/activity/ActivityStep";

describe("ActivityStep expansion", () => {
  it("opens its details on click, not only on hover", () => {
    render(<ActivityStep label="exec" detail="ls -la" tooltipContent={<span>full command output</span>} />);

    const trigger = screen.getByRole("button", { expanded: false });
    expect(screen.queryByText("full command output")).not.toBeInTheDocument();

    fireEvent.click(trigger);
    expect(screen.getByText("full command output")).toBeInTheDocument();
    expect(screen.getByRole("button", { expanded: true })).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { expanded: true }));
    expect(screen.queryByText("full command output")).not.toBeInTheDocument();
  });
});
