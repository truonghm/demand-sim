import { MarkdownTextPrimitive, memoizeMarkdownComponents, useIsMarkdownCodeBlock } from "@assistant-ui/react-markdown";
import remarkGfm from "remark-gfm";
import { cn } from "@/lib/utils";

// The assistant-ui MarkdownText styles, with text-only images and code blocks.
const components = memoizeMarkdownComponents({
  h1: (props) => <h1 className="mt-5 mb-2 text-xl font-semibold first:mt-0" {...props} />,
  h2: (props) => <h2 className="mt-5 mb-2 text-lg font-semibold first:mt-0" {...props} />,
  h3: (props) => <h3 className="mt-4 mb-1.5 text-base font-semibold first:mt-0" {...props} />,
  h4: (props) => <h4 className="mt-3.5 mb-1 font-medium first:mt-0" {...props} />,
  h5: (props) => <h5 className="mt-3 mb-1 text-sm font-semibold first:mt-0" {...props} />,
  h6: (props) => <h6 className="mt-3 mb-1 text-sm font-medium first:mt-0" {...props} />,
  p: (props) => <p className="my-3 leading-relaxed first:mt-0 last:mb-0" {...props} />,
  strong: (props) => <strong className="font-semibold" {...props} />,
  a: ({ href, children, ...props }) => href ? (
    <a href={href} target="_blank" rel="noopener noreferrer" className="text-primary underline underline-offset-2" {...props}>
      {children}
    </a>
  ) : <>{children}</>,
  img: ({ alt }) => alt || null,
  blockquote: (props) => <blockquote className="text-muted-foreground border-muted-foreground/30 my-3 border-s-2 ps-4" {...props} />,
  ul: (props) => <ul className="marker:text-muted-foreground my-3 ms-5 list-disc [&>li]:mt-1" {...props} />,
  ol: (props) => <ol className="marker:text-muted-foreground my-3 ms-5 list-decimal [&>li]:mt-1" {...props} />,
  hr: (props) => <hr className="border-muted-foreground/20 my-3" {...props} />,
  table: (props) => (
    <div className="aui-md-table-wrapper my-3 max-w-full overflow-x-auto first:mt-0 last:mb-0">
      <table className="w-full border-separate border-spacing-0 text-start text-sm wrap-normal" {...props} />
    </div>
  ),
  th: (props) => (
    <th className="bg-muted px-3 py-1.5 text-start font-medium first:rounded-ss-lg last:rounded-se-lg" {...props} />
  ),
  td: (props) => (
    <td className="border-muted-foreground/20 border-s border-b px-3 py-1.5 text-start align-top last:border-e" {...props} />
  ),
  tr: (props) => <tr className="[&:last-child>td:first-child]:rounded-es-lg [&:last-child>td:last-child]:rounded-ee-lg" {...props} />,
  pre: (props) => (
    <pre className="border-border/50 bg-muted/30 my-3 overflow-x-auto rounded-xl border p-3.5 text-[13px]" {...props} />
  ),
  code: function Code({ className, ...props }) {
    const block = useIsMarkdownCodeBlock();
    return <code className={cn(!block && "bg-muted rounded-md px-1.5 py-0.5 text-[0.85em]", className)} {...props} />;
  },
});

export function MarkdownText() {
  return (
    <MarkdownTextPrimitive
      className="aui-md"
      components={components}
      remarkPlugins={[remarkGfm]}
      smooth={false}
      defer
    />
  );
}
