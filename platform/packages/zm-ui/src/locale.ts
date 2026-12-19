// How the client writes money, numbers and dates (`GET /app/ui`'s `locale`: its workflow's `org.locale` and
// `org.calendar.timezone`). The one place the browser's formatting reads them: no other file names "en-IN", "INR" or
// a timezone. The shell sets it once the release is read (`setLocale`); until then, and in the owner console and
// previews with none, it is the platform's default, India, as `zm_schema.locale` is on the server.

export type Locale = {
  /** ISO 4217, e.g. "INR", "AED". */
  currency: string;
  /** BCP 47, e.g. "en-IN" (lakh, crore), "en-AE". */
  number_format: string;
  /** ISO 3166-1 alpha-2, e.g. "IN". */
  country: string;
  /** IANA, e.g. "Asia/Kolkata": dates and times people see are in it. */
  timezone: string;
};

export const DEFAULT_LOCALE: Locale = {
  currency: "INR",
  number_format: "en-IN",
  country: "IN",
  timezone: "Asia/Kolkata",
};

let current: Locale = DEFAULT_LOCALE;

/** The client's locale from now on; missing parts (or none) are the default's. */
export function setLocale(next: Partial<Locale> | null | undefined): void {
  current = usable({ ...DEFAULT_LOCALE, ...(next ?? {}) });
}

/** Whether `make` runs: `Intl` throws a RangeError on a tag, currency or timezone it can't use. */
function works(make: () => unknown): boolean {
  try {
    make();
    return true;
  } catch {
    return false;
  }
}

/**
 * The locale with each part this browser can't use put back to the default's, so one bad value in a release
 * (the server checks the shape, not what each browser knows) can't make every amount and date on the page throw.
 */
function usable(l: Locale): Locale {
  const number_format = works(() => new Intl.NumberFormat(l.number_format)) ? l.number_format : DEFAULT_LOCALE.number_format;
  const currency = works(() => new Intl.NumberFormat(number_format, { style: "currency", currency: l.currency }))
    ? l.currency
    : DEFAULT_LOCALE.currency;
  const timezone = works(() => new Intl.DateTimeFormat(number_format, { timeZone: l.timezone })) ? l.timezone : DEFAULT_LOCALE.timezone;
  return { ...l, number_format, currency, timezone };
}

export const getLocale = (): Locale => current;

/** Whether amounts are said in lakh and crore (an Indian number format) rather than thousands and millions. */
export const usesLakh = (l: Locale = current) =>
  l.number_format.endsWith("-IN");

/** A number formatter in the client's number format. */
export const numberFormat = (options?: Intl.NumberFormatOptions) =>
  new Intl.NumberFormat(current.number_format, options);

/** A money formatter in the client's currency: "₹25,00,000", "AED 250,000". */
export const moneyFormat = (options?: Intl.NumberFormatOptions) =>
  numberFormat({
    style: "currency",
    currency: current.currency,
    currencyDisplay: "narrowSymbol",
    ...options,
  });

/** A date formatter in the client's format and timezone. */
export const dateFormat = (options?: Intl.DateTimeFormatOptions) =>
  new Intl.DateTimeFormat(current.number_format, {
    timeZone: current.timezone,
    ...options,
  });

/** How the currency is written before an amount: "₹", "AED", "£". */
export function currencySymbol(): string {
  return (
    moneyFormat()
      .formatToParts(0)
      .find((p) => p.type === "currency")?.value ?? current.currency
  );
}
