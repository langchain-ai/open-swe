Design QA screenshots the pull request's preview beside its base to show what a person would see change.

Its work is needed when the change can alter what renders:

- markup or JSX: elements, their order, their attributes or which component renders
- styles: class names, CSS, Tailwind or theme tokens, inline styles, layout
- copy a person reads: labels, headings, messages, placeholders, alt text
- icons, images, fonts and other assets
- props, state or conditions that decide what renders, such as a changed default, a new branch that shows or hides an element, or a loading or empty state

Its work is not needed when the rendered shape stays the same:

- hooks, queries, data fetching or other plumbing that feeds the same markup the same kind of data
- types, interfaces and renames
- refactors that move code without changing what renders
- tests, stories, mocks and fixtures
- logging, analytics, metrics and comments
