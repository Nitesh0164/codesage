import { Link } from 'react-router'

import { useMe } from '../api/queries'
import { PageHeading } from '../components/PageHeading'
import { Button } from '../components/ui/button'
import { Card, CardTitle } from '../components/ui/card'

const PARTS = [
  {
    title: 'Only with consent',
    text: 'Reviews are off for every repository until one of its administrators has read what happens to the code and agreed. It can be withdrawn at any time.',
  },
  {
    title: 'Comments where they belong',
    text: 'CodeSage looks at the changed lines of Python code, together with two static checkers, and writes its findings next to them in the pull request.',
  },
  {
    title: 'Careful with secrets',
    text: 'Before code is sent to OpenAI, CodeSage searches it for keys and passwords and removes what it finds. Such a search can miss something.',
  },
]

export function Landing() {
  const me = useMe().data
  return (
    <div className="space-y-12 py-6 sm:py-12">
      <div className="max-w-2xl space-y-5">
        <PageHeading title="AI reviews for pull requests">
          AI reviews for your pull requests, if you want them
        </PageHeading>
        <p className="text-lg text-muted">
          CodeSage is a GitHub App that reads the changes of a pull request and comments on
          bugs, security holes and code that will be hard to maintain.
        </p>
        <Button asChild>
          {me ? (
            <Link to="/overview">Open the dashboard</Link>
          ) : (
            <Link to="/login">Sign in</Link>
          )}
        </Button>
      </div>
      <div className="grid gap-4 md:grid-cols-3">
        {PARTS.map(({ title, text }) => (
          <Card key={title}>
            <CardTitle>{title}</CardTitle>
            <p className="mt-2 text-sm text-muted">{text}</p>
          </Card>
        ))}
      </div>
    </div>
  )
}
