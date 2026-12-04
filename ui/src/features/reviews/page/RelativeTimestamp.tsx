import { useRelativeTime } from "@/lib/useRelativeTime"

export function RelativeTimestamp({ value }: { value: string }) {
  const timestamp = new Date(value).getTime()
  const label = useRelativeTime(timestamp)

  return (
    <time
      dateTime={value}
      title={new Date(timestamp).toLocaleString(undefined, {
        dateStyle: "full",
        timeStyle: "long",
      })}
    >
      {label}
    </time>
  )
}
