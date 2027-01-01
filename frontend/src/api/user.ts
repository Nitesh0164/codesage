import { createContext, useContext } from 'react'

import type { Me } from './types'

export const UserContext = createContext<Me | null>(null)

/** The signed-in user. Only inside of `RequireUser`. */
export function useUser(): Me {
  const me = useContext(UserContext)
  if (me === null) {
    throw new Error('useUser is used outside of RequireUser')
  }
  return me
}
