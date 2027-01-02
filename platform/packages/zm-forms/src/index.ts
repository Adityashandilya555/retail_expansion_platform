// @zm/forms (S1-15, #28): renders compiled forms (#19) on Mantine and validates them with Ajv 2020.
export { ZmForm } from "./LazyZmForm";
export type { FormHandle, People, Person, UniqueClash, ZmFormProps } from "./ZmForm";
export { ajv, fillTargets, formErrors, type FieldError, type FieldSchema, type FormSchema } from "./validate";
export { downloadFile, FileApiError, FileOpens, put as putFile, type FileApi } from "./FileSlot";
export { ApprovalBar, type ApprovalBarProps, type ApprovalChoices } from "./ApprovalBar";
export { addressText, amountOf, amountWords, composeAddress, currencyText, dateText, percentText, rangeLength, rangeText, ratingText, typedText, unitText, unitWord, type Address } from "./format";
export { Guidance } from "./Guidance";
export type { LoadPicks, LookupValue, Pick, Picks } from "./LookupField";
