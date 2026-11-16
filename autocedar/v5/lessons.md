# Lessons from earlier evaluations

Blind reviewers compared policies written for other documents and named these faults again and again. They are
about what a good policy is, not about any one document.

1. A role applies to something: the chair of this conference, the instructor of this offering, the doctor of this
   patient. A global flag or a free-text role string lets a role act everywhere.
2. What the system knows (the phase of a process, whether registration is closed, who submitted a review, declared
   conflicts) belongs in entity attributes the policy reads. Request context is for facts of the request itself
   (the value being entered, how the user authenticated). A fact the caller supplies is a fact the caller can fake.
3. A missing optional attribute or context field must not open access. If a rule needs a fact, require it, or test
   for it so that its absence denies.
4. "Only X may" belongs in the schema too: give each action only the principal types that may perform it.
5. When the document makes logging in a precondition, the policy should require it, except for what the document
   allows before login.
6. Model what a person may do, not each screen, message or error dialog of a flow. An error path or a cancelled
   step is a reason to deny, not a permission of its own.
7. Background, marketing and deployment remarks (a demo site, the kind of computer a user has) are not access rules
   unless the document makes them conditions on who may do what.
8. The results of a step (bills sent, schedules levelled) are not conditions for starting that step.
9. Everyone the document gives a duty to, and every stage of the process, needs the access to do it — and no more.
10. A protection the document states (ownership, a conflict of interest, a closed period) applies to every action
    that touches the protected thing, not only to one of them.
11. Name the principal type in every permit (`principal is Registrar`). Relying on the schema alone to keep other
    principals out leaves the policy open wherever a request is not checked against the schema.
12. When the document asks for stronger protection of something (for example "extra security measures" for
    sensitive data), make that protection a condition of every access to it, such as a stronger authentication fact
    in the request; ordinary login is not the extra measure.
13. A window that limits changes (a registration or add/drop period) does not limit reading: people keep access to
    view their own records unless the document says otherwise.
