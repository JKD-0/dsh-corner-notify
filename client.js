/**
 * Browser half of dsh-notify-ai: tells the Host which session the page is
 * showing while the window is actually visible, so a finished dot disappears
 * the moment the user looks at that conversation.
 *
 * It registers an invisible cell in `conversation.input.left`, a
 * session-scoped slot: its props carry the session id of whatever conversation
 * the page has open, and the effect re-runs when the user switches. The Host
 * route then drops the matching finished dot from the corner window.
 *
 * The report is a short heartbeat rather than a one-shot mount message: the
 * Host treats "reported within the last half minute" as "the user is looking",
 * so a paused or minimized window stops suppressing its own finished dots.
 */

window.__ModuleLoader__.load({
  id: 'dsh-notify-ai',
  factory(require) {
    const React = require('react')

    const HEARTBEAT_MS = 10_000

    /** Report the open session while visible; renders nothing at all. */
    function ActiveSessionReporter({ sessionId }) {
      React.useEffect(() => {
        if (typeof sessionId !== 'string' || sessionId === '') return () => {}
        const report = () => {
          if (document.visibilityState === 'hidden') return
          void fetch(`dsh-notify/active?session=${encodeURIComponent(sessionId)}`, {
            method: 'POST',
            credentials: 'same-origin',
            headers: { accept: 'application/json' },
          }).catch(() => {})
        }
        report()
        const timer = setInterval(report, HEARTBEAT_MS)
        const onVisibility = () => {
          if (document.visibilityState === 'visible') report()
        }
        document.addEventListener('visibilitychange', onVisibility)
        return () => {
          clearInterval(timer)
          document.removeEventListener('visibilitychange', onVisibility)
        }
      }, [sessionId])
      return null
    }

    return {
      inject: ['slots'],
      apply(ctx) {
        ctx.slots.inject('conversation.input.left', () => ctx.slots.register({
          name: 'conversation.input.left',
          id: 'dsh-notify-active',
          order: 900,
        }, ActiveSessionReporter))
      },
    }
  },
})
