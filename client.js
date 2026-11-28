/**
 * Browser half of dsh-notify-ai: tells the Host which session the page is
 * showing, so a finished dot disappears the moment the user opens that
 * conversation.
 *
 * It registers an invisible cell in `conversation.input.left`, a
 * session-scoped slot: its props carry the session id of whatever conversation
 * the page has open, and the effect re-runs when the user switches. Reports are
 * event-driven — a switch, or a visible/hidden change — never a timer.
 */

window.__ModuleLoader__.load({
  id: 'dsh-notify-ai',
  factory(require) {
    const React = require('react')

    /** Report the open session and whether this window is actually visible. */
    function ActiveSessionReporter({ sessionId }) {
      React.useEffect(() => {
        if (typeof sessionId !== 'string' || sessionId === '') return () => {}
        const report = () => {
          const visible = document.visibilityState === 'visible' ? '1' : '0'
          void fetch(
            `dsh-notify/active?session=${encodeURIComponent(sessionId)}&visible=${visible}`,
            { method: 'POST', credentials: 'same-origin', headers: { accept: 'application/json' } },
          ).catch(() => {})
        }
        // Mount = the user opened this conversation; switching re-runs the effect.
        report()
        document.addEventListener('visibilitychange', report)
        return () => document.removeEventListener('visibilitychange', report)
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
