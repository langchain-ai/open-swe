Report who a pull request's open review request is assigned to and where it was posted: who requested it, a link to the card Robin posted (`slack_card`; the channel depends on the code changed) or to the original human message Robin is watching (`slack_post`), reviewers who accepted, pending picks with when they must accept by and any snooze, people released after declining or not accepting, GitHub approvals, and each code owner area of the changed files with who is assigned to and who approved it.
Use it to answer "who is reviewing this?", "who is this assigned to?" or "where was the review request posted?" before answering from memory, since assignments change while you are not running.
Slack links are only returned for verified public, internal channels.
Empty link fields do not mean nothing was posted.
`open_review_request` is false when the pull request has none.
