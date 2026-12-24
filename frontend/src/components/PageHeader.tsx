import type { ReactNode } from "react";

/** The top of a page, the same everywhere: the title and one line about it,
 *  with the page's main buttons beside them (below on a narrow screen). */
export function PageHeader({ title, children, actions }: { title: string; children?: ReactNode; actions?: ReactNode }) {
  return (
    <header className="mb-6 flex flex-wrap items-end justify-between gap-x-6 gap-y-3">
      <div className="min-w-0 flex-1 basis-72">
        <h1 className="text-2xl sm:text-3xl font-semibold tracking-tight">{title}</h1>
        {children && <p className="mt-1 max-w-xl text-sm text-ink-300">{children}</p>}
      </div>
      {actions && <div className="flex shrink-0 flex-wrap items-center gap-2 [&>*]:whitespace-nowrap">{actions}</div>}
    </header>
  );
}
