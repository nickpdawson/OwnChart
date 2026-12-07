import Link from "next/link";

// Replaces Next's default 404 so the skip link in the root layout has a
// #main-content target on every page.
export default function NotFound() {
  return (
    <main
      id="main-content"
      tabIndex={-1}
      className="mx-auto flex min-h-screen max-w-sm flex-col justify-center px-6"
    >
      <h1 className="font-serif text-3xl">Page not found</h1>
      <p className="mt-3 text-sm text-muted">
        This address does not match any page. Check the link, or go back to your record.
      </p>
      <Link
        href="/dashboard"
        className="mt-6 inline-flex min-h-11 items-center self-start rounded-md border border-muted/30 px-4 text-sm hover:border-muted/60"
      >
        Go to Home
      </Link>
    </main>
  );
}
