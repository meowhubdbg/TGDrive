import { formatByteProgress } from "../../shared/types";
import type { ScratchSnapshot } from "./performanceApi";
import { t, useLanguage } from "../../shared/i18n";

export default function StreamMemoryFact({
    scratch,
}: {
    scratch?: ScratchSnapshot;
}) {
    useLanguage();
    if (!scratch) return null;
    return (
        <div>
            <dt>{t("Active stream memory")}</dt>
            <dd>{formatByteProgress(scratch.bytes, scratch.max_bytes)}</dd>
            <small>
                {scratch.active_streams} streams · {scratch.waiting_heads}{" "}
                waiting for memory; separate from retained cache
            </small>
        </div>
    );
}
