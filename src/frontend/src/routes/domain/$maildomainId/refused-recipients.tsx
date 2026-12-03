import { createFileRoute } from "@tanstack/react-router";

import { AdminLayout } from "@/features/layouts/components/admin/admin-layout";
import { AdminRefusedRecipientsViewPageContent } from "@/features/layouts/components/admin/refused-recipients-view/page-content";

const AdminDomainRefusedRecipientsPage = () => (
  <AdminLayout currentTab="refused-recipients">
    <AdminRefusedRecipientsViewPageContent />
  </AdminLayout>
);

export const Route = createFileRoute("/domain/$maildomainId/refused-recipients")({
  component: AdminDomainRefusedRecipientsPage,
});
