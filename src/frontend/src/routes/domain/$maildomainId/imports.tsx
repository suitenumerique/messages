import { useMemo } from "react";
import { createFileRoute, useNavigate, useParams, useSearch } from "@tanstack/react-router";

import { MaildomainsImportsListStatusItem as ListStatus } from "@/features/api/gen";
import { AdminLayout } from "@/features/layouts/components/admin/admin-layout";
import { AdminImportsViewPageContent } from "@/features/layouts/components/admin/imports-view/page-content";
import { NewImportAction } from "@/features/layouts/components/admin/imports-view/new-import-action";
import { ImportHelper } from "@/features/utils/import-helper";
import { useSearchablePagination } from "@/hooks/use-searchable-pagination";

const AdminDomainImportsPage = () => {
  const { maildomainId } = useParams({ strict: false }) as { maildomainId?: string };
  // `status` holds the listed statuses, comma-separated; absent, the ones
  // still to watch.
  const { status } = useSearch({ strict: false }) as { status?: string };
  const statuses = useMemo(() => ImportHelper.parseListStatuses(status), [status]);
  const navigate = useNavigate();
  const { pagination, searchQuery, setSearchQuery } = useSearchablePagination({
    resetKey: maildomainId,
  });

  const handleStatusesChange = (next: ListStatus[]) => {
    pagination.setPage(1);
    pagination.setPagesCount(undefined);
    navigate({
      to: ".",
      search: ImportHelper.isDefaultListStatuses(next) ? {} : { status: next.join(",") },
      replace: true,
    });
  };

  return (
    <AdminLayout currentTab="imports" actions={<NewImportAction />}>
      <AdminImportsViewPageContent
        pagination={pagination}
        searchQuery={searchQuery}
        onSearchChange={setSearchQuery}
        statuses={statuses}
        onStatusesChange={handleStatusesChange}
      />
    </AdminLayout>
  );
};

export const Route = createFileRoute("/domain/$maildomainId/imports")({
  component: AdminDomainImportsPage,
});
