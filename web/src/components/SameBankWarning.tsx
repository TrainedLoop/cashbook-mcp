import type { FoundItem } from "../api";

type Props = { bank: string } & Pick<FoundItem, "same_bank_as" | "same_bank_certain">;

export default function SameBankWarning({ bank, same_bank_as, same_bank_certain }: Props) {
  if (!same_bank_as) return null;
  return (
    <p className={same_bank_certain ? "error" : "muted"}>
      {same_bank_certain ? (
        <>{bank} is already connected as <strong>{same_bank_as}</strong>. Adding it again counts its money twice.</>
      ) : (
        <>
          This may be the same bank as <strong>{same_bank_as}</strong>: the names match, but the accounts could not be
          compared. If it is, adding it counts its money twice.
        </>
      )}
    </p>
  );
}
