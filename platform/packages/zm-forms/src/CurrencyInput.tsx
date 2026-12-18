// A currency input (issue 338): Mantine's NumberInput with the client's currency and digit grouping (`@zm/ui`
// locale.ts: ₹ and lakh for en-IN) that also takes the shorthand people write (25 L, 2.5 cr, 50k), typed or pasted, and
// says the amount in words under the box. The value stays a plain number in the client's currency, so what is stored
// and sent is unchanged. A currency field and a line item's amount both use it.
import { NumberInput, Text, type NumberInputProps } from "@mantine/core";
import { Fragment, useRef, useState, type ClipboardEvent, type KeyboardEvent, type ReactNode } from "react";
import { currencySymbol, usesLakh } from "@zm/ui";
import { amountOf, amountWords, isScaleStart } from "./format";

/** What a refused paste says. */
export const AMOUNT_ERROR = "Enter an amount, like 25,00,000 or 25 L";

/** How the box shows an amount in the client's currency: "₹ 25,00,000" (INR, en-IN), "AED 2,500,000". */
export const moneyBox = () =>
  ({
    prefix: `${currencySymbol()} `,
    thousandSeparator: ",",
    thousandsGroupStyle: usesLakh() ? "lakh" : "thousand",
  }) as const;

/** The input's description under it, help first: the parts screen readers announce with the field (not a live
 * region). Nothing when there is none, so the input isn't described by an empty element. */
export function describedBy(...parts: ReactNode[]): Pick<NumberInputProps, "description" | "descriptionProps" | "inputWrapperOrder"> {
  const shown = parts.filter((p) => p !== null && p !== undefined && p !== false && p !== "");
  if (shown.length === 0) return {};
  return { description: shown.map((p, i) => <Fragment key={i}>{p}</Fragment>), descriptionProps: { component: "div" }, inputWrapperOrder: ["label", "input", "description", "error"] };
}

/** A box's value as a number; null for "" and in-between input such as "-". */
const numberOf = (v: number | string): number | null => (typeof v === "number" ? v : v.trim() !== "" && Number.isFinite(Number(v)) ? Number(v) : null);

/** A plain number pasted (digits, commas, a point, a sign): NumberInput puts it in where the cursor is, as before. */
const PLAIN = /^\s*-?[\d,]*\.?\d*\s*$/;

export type CurrencyInputProps = Omit<NumberInputProps, "value" | "onChange" | "description" | "descriptionProps" | "inputWrapperOrder"> & {
  value: number | string;
  onChange: (value: number | string) => void;
  /** The field's help, drawn before the amount in words. */
  help?: ReactNode;
};

export function CurrencyInput({ value, onChange, help, error, readOnly, onKeyDown, onPasteCapture, ...props }: CurrencyInputProps) {
  const [refused, setRefused] = useState(false);
  // a scale word being typed after a number, with the number as typed: "25" and "la" on the way to "25 lakh". NumberInput
  // would drop the letters, so they are caught on key-down and the value set from the whole text.
  const typing = useRef<{ base: string; word: string } | null>(null);
  const amount = numberOf(value);

  const change = (v: number | string) => {
    setRefused(false);
    onChange(v);
  };

  const keyDown = (e: KeyboardEvent<HTMLInputElement>) => {
    onKeyDown?.(e);
    if (readOnly || e.ctrlKey || e.metaKey || e.altKey) return;
    if (/^[a-z]$/i.test(e.key)) {
      const base = typing.current?.base ?? (amount === null ? null : String(value));
      const word = (typing.current?.word ?? "") + e.key.toLowerCase();
      if (base === null || !isScaleStart(word)) {
        typing.current = null; // not a scale word: NumberInput drops the letter, as before
        return;
      }
      e.preventDefault();
      typing.current = { base, word };
      const n = amountOf(`${base} ${word}`); // null while the word is half typed ("la"): the box keeps what it shows
      if (n !== null) change(n);
    } else if ((e.key.length === 1 && e.key !== " ") || e.key === "Backspace" || e.key === "Delete") {
      typing.current = null; // the number itself changes
    }
  };

  // in the capture phase, before NumberInput's own paste handler, which would keep the digits it finds ("about 25
  // lakhs" → 25): a paste is the whole amount or nothing
  const paste = (e: ClipboardEvent<HTMLInputElement>) => {
    onPasteCapture?.(e);
    const text = e.clipboardData.getData("text");
    if (readOnly || PLAIN.test(text)) return;
    e.preventDefault();
    e.stopPropagation();
    typing.current = null;
    const n = amountOf(text);
    if (n === null) setRefused(true);
    else change(n);
  };

  return (
    <NumberInput
      {...props}
      {...moneyBox()}
      {...describedBy(
        help,
        amount !== null && (
          <Text component="div" inherit data-zm-words="">
            {amountWords(amount)}
          </Text>
        ),
      )}
      readOnly={readOnly}
      value={value}
      onChange={change}
      error={refused ? AMOUNT_ERROR : error}
      onKeyDown={keyDown}
      onPasteCapture={paste}
    />
  );
}
