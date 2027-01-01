import type { ReactNode } from 'react'

import { useAdminSettings } from '../../api/admin'
import { ConfirmDialog } from '../../components/admin/ConfirmDialog'
import { PageHeading } from '../../components/PageHeading'
import { ActionError, LoadError, Loading } from '../../components/states'
import { Badge } from '../../components/ui/badge'
import { Card, CardTitle } from '../../components/ui/card'

export function Switches() {
  const settings = useAdminSettings()
  return (
    <div className="space-y-6">
      <PageHeading title="Switches">Switches</PageHeading>
      {settings.data ? (
        <>
          {settings.isError && <ActionError error={settings.error} />}
          <Ai on={settings.data.ai_enabled} isLive={settings.data.openai_live} />
          <SandboxSwitch on={settings.data.sandbox_enabled} />
          <NewAccounts on={settings.data.signups_enabled} />
        </>
      ) : settings.isError ? (
        <LoadError error={settings.error} onRetry={() => void settings.refetch()} />
      ) : (
        <Loading what="the switches" />
      )}
    </div>
  )
}

function Ai({ on, isLive }: { on: boolean; isLive: boolean }) {
  return (
    <SwitchCard
      name="AI"
      on={on}
      text={
        on
          ? 'Repositories with consent are reviewed with the help of the AI.'
          : 'No code is sent to OpenAI.'
      }
    >
      {on ? (
        <ConfirmDialog
          trigger="Switch AI off"
          variant="outline"
          title="Switch AI off?"
          confirm="Switch off"
          change={{ kind: 'switch', name: 'ai', on: false }}
        >
          <p>
            No new question is sent to the AI, for nobody. Reviews that need it end without
            one. A question that was sent already can still cost money.
          </p>
        </ConfirmDialog>
      ) : (
        <ConfirmDialog
          trigger="Switch AI on"
          title="Switch AI on? This can cost money"
          confirm="Switch on, it can cost money"
          change={{ kind: 'switch', name: 'ai', on: true }}
        >
          <p>
            CodeSage then sends changed code of every repository with consent to OpenAI, and
            pays for each question, up to the limits of the day and of the month.
          </p>
          {!isLive && (
            <p>
              At the moment the server does not allow real calls (OPENAI_LIVE), so a stand-in
              answers. As soon as that is changed on the server, real money is spent without
              another question here.
            </p>
          )}
        </ConfirmDialog>
      )}
    </SwitchCard>
  )
}

function SandboxSwitch({ on }: { on: boolean }) {
  return (
    <SwitchCard
      name="Sandbox"
      on={on}
      text={
        on
          ? 'Generated tests run for the approved repositories.'
          : 'No code of a repository is run.'
      }
    >
      {on ? (
        <ConfirmDialog
          trigger="Switch the sandbox off"
          variant="outline"
          title="Switch the sandbox off?"
          confirm="Switch off"
          change={{ kind: 'switch', name: 'sandbox', on: false }}
        >
          <p>No new test is started, for no repository. The approvals stay as they are.</p>
        </ConfirmDialog>
      ) : (
        <ConfirmDialog
          trigger="Switch the sandbox on"
          title="Switch the sandbox on?"
          confirm="Switch on"
          change={{ kind: 'switch', name: 'sandbox', on: true }}
        >
          <p>
            CodeSage then runs code of every approved private repository on the server, in
            containers without a network. Check the list of approvals first.
          </p>
        </ConfirmDialog>
      )}
    </SwitchCard>
  )
}

function NewAccounts({ on }: { on: boolean }) {
  return (
    <SwitchCard
      name="New accounts"
      on={on}
      text={
        on
          ? 'Everybody with a GitHub account can sign in.'
          : 'Only who has signed in before, and the administrators, can sign in.'
      }
    >
      {on ? (
        <ConfirmDialog
          trigger="Switch new accounts off"
          variant="outline"
          title="Switch new accounts off?"
          confirm="Switch off"
          change={{ kind: 'switch', name: 'signups', on: false }}
        >
          <p>
            Whoever has never signed in is sent away, and nothing about them is stored.
            Everybody else goes on as before.
          </p>
        </ConfirmDialog>
      ) : (
        <ConfirmDialog
          trigger="Switch new accounts on"
          title="Switch new accounts on?"
          confirm="Switch on"
          change={{ kind: 'switch', name: 'signups', on: true }}
        >
          <p>
            Everybody with a GitHub account can then sign in. Reviews stay off until somebody
            gives consent for a repository.
          </p>
        </ConfirmDialog>
      )}
    </SwitchCard>
  )
}

function SwitchCard({
  name,
  on,
  text,
  children,
}: {
  name: string
  on: boolean
  text: string
  children: ReactNode
}) {
  const id = `switch-${name.toLowerCase().replaceAll(' ', '-')}`
  return (
    <Card aria-labelledby={id}>
      <div className="flex flex-wrap items-center gap-3">
        <CardTitle id={id}>{name}</CardTitle>
        <Badge tone={on ? 'peach' : 'neutral'}>{on ? 'On' : 'Off'}</Badge>
      </div>
      {/* Says it aloud when it changes. */}
      <p role="status" className="mt-2 text-sm text-muted">
        {text}
      </p>
      <div className="mt-4 flex flex-wrap gap-3">{children}</div>
    </Card>
  )
}
