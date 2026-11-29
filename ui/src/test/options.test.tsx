import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { OptionsFields } from "@/features/settings/OptionsFields";
import type { OptionRule, OptionSpec } from "@/lib/api";

const temperature: OptionSpec = { key: "temperature", label: "Temperatura", kind: "number", default: 0.2, help: "", min: 0, max: 1, step: 0.05, presets: [] };
const effort: OptionSpec = {
  key: "effort", label: "Esfuerzo", kind: "choice", default: "default", help: "", unset: "default",
  choices: [{ value: "default", label: "Por defecto" }, { value: "high", label: "Alto" }],
};
const rule: OptionRule = { when: "effort", op: "!=", value: "default", disables: "temperature", reason: "con esfuerzo no hay temperatura" };

describe("OptionsFields", () => {
  it("dibuja cada opcion segun su kind y avisa las reglas", async () => {
    const onChange = vi.fn();
    render(<OptionsFields labelSuffix="x" specs={[temperature, effort]} rules={[rule]} values={{ effort: "high" }} onChange={onChange} supported={{}} />);
    expect(screen.getByLabelText("Temperatura x")).toHaveAttribute("max", "1");
    expect(screen.getByRole("radio", { name: "Alto" })).toHaveAttribute("aria-checked", "true");
    expect(screen.getByText(/No se enviará: con esfuerzo no hay temperatura/)).toBeInTheDocument();
    await userEvent.click(screen.getByRole("radio", { name: "Por defecto" }));
    expect(onChange).toHaveBeenCalledWith("effort", "default");
  });

  it("en un rol hereda y se puede volver a heredar", async () => {
    const onChange = vi.fn();
    render(<OptionsFields layout="row" labelSuffix="coder" specs={[effort]} rules={[]} values={{ effort: "high" }} inherited={{ effort: "default" }} onChange={onChange} supported={{}} />);
    await userEvent.click(screen.getByRole("button", { name: "Heredar" }));
    expect(onChange).toHaveBeenCalledWith("effort", null);
  });

  it("sin opciones declaradas lo dice (CLI)", () => {
    render(<OptionsFields labelSuffix="x" specs={[]} rules={[]} values={{}} onChange={vi.fn()} supported={{}} />);
    expect(screen.getByText(/no tiene opciones ajustables/)).toBeInTheDocument();
  });
});

describe("OptionsFields con las capacidades del modelo", () => {
  const caps = {
    temperature: { supported: false, choices: null, default: null, source: "catalog" as const },
    effort: { supported: true, choices: ["high"], default: "high", source: "provider" as const },
  };

  it("oculta lo que el modelo no usa y deja solo sus niveles", () => {
    const effortAll: OptionSpec = { ...effort, choices: [...effort.choices!, { value: "low", label: "Bajo" }] };
    render(<OptionsFields labelSuffix="x" specs={[temperature, effortAll]} rules={[]} values={{}} onChange={vi.fn()} supported={{}} caps={caps} />);
    expect(screen.queryByLabelText("Temperatura x")).not.toBeInTheDocument();
    expect(screen.getByText(/Este modelo no usa temperatura \(según models.dev\)/)).toBeInTheDocument();
    expect(screen.queryByRole("radio", { name: "Bajo" })).not.toBeInTheDocument();
    expect(screen.getByRole("radio", { name: "Por defecto · Alto" })).toBeInTheDocument();
    expect(screen.getByText("según el proveedor")).toBeInTheDocument();
  });

  it("sin datos del modelo ofrece todo y pide probar", () => {
    render(<OptionsFields labelSuffix="x" specs={[effort]} rules={[]} values={{}} onChange={vi.fn()} supported={{}} caps={{}} />);
    expect(screen.getByRole("radio", { name: "Alto" })).toBeInTheDocument();
    expect(screen.getByText(/sin confirmar para este modelo/)).toBeInTheDocument();
  });
});
