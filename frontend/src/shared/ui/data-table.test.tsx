import { describe, it, expect, vi } from "vitest";
import { render as renderView, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ColumnDef } from "@tanstack/react-table";
import { NextIntlClientProvider } from "next-intl";
import messages from "@/messages/en.json";
import { dataTableFeatures, DataTable } from "@/shared/ui/data-table";

vi.unmock("next-intl");

function render(table: React.ReactElement) {
  return renderView(
    <NextIntlClientProvider locale="en" timeZone="UTC" messages={messages}>
      {table}
    </NextIntlClientProvider>,
  );
}

interface TestRow {
  id: string;
  name: string;
  value: number;
}

const columns: ColumnDef<typeof dataTableFeatures, TestRow, unknown>[] = [
  { accessorKey: "name", header: "Name" },
  { accessorKey: "value", header: "Value" },
];

const sampleData: TestRow[] = [
  { id: "1", name: "Alpha", value: 10 },
  { id: "2", name: "Beta", value: 20 },
  { id: "3", name: "Gamma", value: 30 },
];

describe("DataTable", () => {
  it("renders column headers", () => {
    render(<DataTable columns={columns} data={sampleData} />);

    expect(screen.getByText("Name")).toBeInTheDocument();
    expect(screen.getByText("Value")).toBeInTheDocument();
  });

  it("renders data rows", () => {
    render(<DataTable columns={columns} data={sampleData} />);

    expect(screen.getByText("Alpha")).toBeInTheDocument();
    expect(screen.getByText("Beta")).toBeInTheDocument();
    expect(screen.getByText("Gamma")).toBeInTheDocument();
    expect(screen.getByText("10")).toBeInTheDocument();
    expect(screen.getByText("20")).toBeInTheDocument();
    expect(screen.getByText("30")).toBeInTheDocument();
  });

  it("shows empty state when data is empty", () => {
    render(<DataTable columns={columns} data={[]} />);

    expect(screen.getByText("No data")).toBeInTheDocument();
  });

  it("shows loading skeleton when isLoading is true", () => {
    const { container } = render(
      <DataTable columns={columns} data={[]} isLoading />,
    );

    // Loading state renders Skeleton divs (data-slot="skeleton")
    const skeletons = container.querySelectorAll('[data-slot="skeleton"]');
    expect(skeletons.length).toBeGreaterThan(0);
  });

  describe("pagination", () => {
    const moves = [5, 6].flatMap((total) =>
      [1, 2, 3].flatMap((page) => [
        { total, page, action: "Previous page", target: page - 1 },
        { total, page, action: "Next page", target: page + 1 },
      ]),
    );

    it.each(moves)("$action from page $page for $total items", async ({ total, page, action, target }) => {
      const user = userEvent.setup();
      const onPageChange = vi.fn();
      render(
        <DataTable
          columns={columns}
          data={sampleData}
          page={page}
          pageSize={2}
          total={total}
          onPageChange={onPageChange}
        />,
      );

      expect(screen.getByText(`${total} items, page ${page}/3`)).toBeInTheDocument();
      const button = screen.getByRole("button", { name: action });
      const outside = target < 1 || target > 3;
      expect(button).toHaveProperty("disabled", outside);
      await user.click(button);
      if (outside) {
        expect(onPageChange).not.toHaveBeenCalled();
      } else {
        expect(onPageChange).toHaveBeenCalledExactlyOnceWith(target);
      }
    });

    it("does not show pagination when total fits in one page", () => {
      render(
        <DataTable
          columns={columns}
          data={sampleData}
          page={1}
          pageSize={20}
          total={3}
          onPageChange={vi.fn()}
        />,
      );

      expect(screen.queryByText(/items/)).not.toBeInTheDocument();
    });
  });

  it("calls onRowClick when a row is clicked", async () => {
    const user = userEvent.setup();
    const onRowClick = vi.fn();

    render(
      <DataTable
        columns={columns}
        data={sampleData}
        onRowClick={onRowClick}
      />,
    );

    await user.click(screen.getByText("Alpha"));
    expect(onRowClick).toHaveBeenCalledWith(sampleData[0]);
  });
});
