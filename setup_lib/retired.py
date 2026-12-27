"""Files and harness entries that older versions installed and this one does not.

Setup removes one only when its content is exactly what an older version
shipped. A copy that you or the agent changed stays.
"""

# Path below ~/.prime/agent -> SHA-256 of each shipped version of the file.
FILES = {
    "PORTABLE_CONTEXT.md": (
        "648cd60a3e827f7d60dc8bc126226915c77237c93297eccf0eee4411d56c17e6",
        "7fe7054e51cccfad2eb24a3a94fcd716264f8bfe4df597bdc066d240e8d79634",
        "fb872ff52c1e2b1522899b942a3700938d301b9c2145a2e601c6c07e006cfcd9",
        "40b393ec998178382fca14688db49691435d8de2c992b07edf259f25f7a4c02b",
        "846acb51b7732e900fc9b746f46d9428637feebbc459d08fa8b61be987b294fc",
    ),
    "skills/agentic-code-qa/references/qa-factory.md": (
        "c74ee86d2355db2d0535f2f9a85eef28a774a0ea834bcce981a9989718bc6c18",
    ),
}

# (kind, ID) -> SHA-256 of the shipped entry content.
ENTRIES = {
    (
        "memory",
        "general-engineering-working-practices",
    ): "cffca0c0b4f8348938c9a8d26723903345020d0e26b5b567af1f89adfb6da976",
    (
        "memory",
        "modern-repo-testing-playbook",
    ): "9c33820b7032cb2d216343aded277bce8271198b729a1f3d6c1501ffcb85dea3",
    (
        "prompt",
        "adaptive-agentic-code-qa",
    ): "4d938f97344498e9c98f77f357cd439c81dce1c276de540c531025de6cb14d91",
    (
        "prompt",
        "adaptive-quality-tool-selection",
    ): "324cd67502ba8ba92eb021265888e91cea4efbda82bef45245319352be7a2e9c",
    (
        "prompt",
        "auto-setup-new-repos",
    ): "ea0d0403bb77f27f5fa610869caeb223e8dcac6d6a1b221da3c55a12836b9735",
    (
        "prompt",
        "optional-version-control-tracking",
    ): "7096dbf3771cdd480c631e3737f88135fd1109daf0b1123f80976d841eef2328",
    (
        "prompt",
        "planning-review-implementation-flow",
    ): "db764f37723ca61cb5bfec85db449d14957a24a085d1c6b2c1bf679cf56736da",
    (
        "prompt",
        "provider-rate-limit-recovery",
    ): "c94e7e35b6825129e2d5f0db41fde5250327a47866283eb5f2c9d0dd3046cfae",
    (
        "prompt",
        "research-unspecified-objectives",
    ): "ab2f1fa662f47875a523c7fe113817764884d07a382d24d1232de692ff854c49",
    (
        "prompt",
        "session-bootstrap-self-improvement",
    ): "2a7eff1bbb236a890bf7d9a71b17d06d0368fa00c3a9f8edb8c5aacbb0f7d34c",
    (
        "prompt",
        "use-general-engineering-practices",
    ): "b2659a3d6e045614d49451ff298d96f6065b2f662b587f33af90e0c3cc464644",
    (
        "prompt",
        "use-modern-testing-playbook",
    ): "84dc6573cb72af5214a2d295ad8e3214c57d359401a33e4995add83cb6eab46a",
    (
        "prompt",
        "use-prime-agent-advanced-features",
    ): "875178e9239c54e85c8db6e4394c7bf125dcd5065415cb9a47446224a9646ea4",
    (
        "prompt",
        "use-project-docs-source",
    ): "9d889f0dcad678902951b1c819c4af9d9214807c1c5ddf8065d813d120d46cd4",
}
