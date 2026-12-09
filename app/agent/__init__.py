"""Implement the Boards-to-Terraform workflow without hosting-specific logic.

The package separates request contracts, external API clients, module indexing,
model-assisted composition, controlled rendering, and recoverable publication.
Azure trigger registration stays in function_app; service.Agent coordinates the
package's components without invoking Terraform or evaluating GitHub CI.
"""
