/** First focusable element of the page: jumps keyboard users past the top bar and rail to main#content. */
export function SkipLink() {
  return (
    <a
      href="#content"
      className="qp-skip-link"
      onClick={(evt) => {
        const main = document.getElementById('content');
        if (!main) return;
        evt.preventDefault();
        main.focus();
      }}
    >
      跳到主要内容
    </a>
  );
}
