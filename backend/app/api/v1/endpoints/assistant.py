"""Job assistant chat: the user writes freely (optionally attaching a CV),
the Orchestrator decides which agents work on the message, and one answer
comes back."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, status

from app.api.resource_dependencies import AuthorizedRecommendationServiceDependency
from app.schemas.error import ErrorResponse
from app.schemas.recommendation import (
    AssistantMessageRequest,
    ConversationData,
    ConversationSummary,
    RecommendationRunData,
)
from app.schemas.response import ApiResponse

router = APIRouter()


@router.post(
    "/messages",
    response_model=ApiResponse[RecommendationRunData],
    status_code=status.HTTP_202_ACCEPTED,
    summary="Send a message to the assistant (starts the multi-agent workflow)",
    responses={
        404: {
            "model": ErrorResponse,
            "description": "The CV or the conversation is not available.",
        },
        409: {
            "model": ErrorResponse,
            "description": "The CV is still being processed, or a message is "
            "still being answered.",
        },
        422: {"model": ErrorResponse, "description": "Empty message without a CV."},
    },
)
async def send_message(
    request: AssistantMessageRequest,
    service: AuthorizedRecommendationServiceDependency,
) -> ApiResponse[RecommendationRunData]:
    run = await service.send(request)
    return ApiResponse(message="Message accepted.", data=run)


@router.get(
    "/runs/{run_id}",
    response_model=ApiResponse[RecommendationRunData],
    summary="Plan, agent progress, message log and answer of one message",
    responses={404: {"model": ErrorResponse, "description": "Run not found."}},
)
async def get_run(
    run_id: UUID,
    service: AuthorizedRecommendationServiceDependency,
) -> ApiResponse[RecommendationRunData]:
    run = await service.get(run_id)
    return ApiResponse(message="Run retrieved.", data=run)


@router.post(
    "/runs/{run_id}/cover-letter/approve",
    response_model=ApiResponse[RecommendationRunData],
    summary="Approve the cover letter written in one answer",
    responses={
        404: {"model": ErrorResponse, "description": "Run not found."},
        409: {
            "model": ErrorResponse,
            "description": "The answer is not finished or has no cover letter.",
        },
    },
)
async def approve_cover_letter(
    run_id: UUID,
    service: AuthorizedRecommendationServiceDependency,
) -> ApiResponse[RecommendationRunData]:
    run = await service.approve_cover_letter(run_id)
    return ApiResponse(message="Cover letter approved.", data=run)


@router.get(
    "/threads",
    response_model=ApiResponse[list[ConversationSummary]],
    summary="List the user's conversations, most recent first",
)
async def list_threads(
    service: AuthorizedRecommendationServiceDependency,
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
) -> ApiResponse[list[ConversationSummary]]:
    threads = await service.list_conversations(limit=limit)
    return ApiResponse(message="Conversations retrieved.", data=threads)


@router.get(
    "/threads/{thread_id}",
    response_model=ApiResponse[ConversationData],
    summary="Every message and answer of one conversation",
    responses={404: {"model": ErrorResponse, "description": "Not found."}},
)
async def get_thread(
    thread_id: UUID,
    service: AuthorizedRecommendationServiceDependency,
) -> ApiResponse[ConversationData]:
    thread = await service.get_conversation(thread_id)
    return ApiResponse(message="Conversation retrieved.", data=thread)


@router.delete(
    "/threads/{thread_id}",
    response_model=ApiResponse[None],
    summary="Delete a conversation and all of its answers",
    responses={404: {"model": ErrorResponse, "description": "Not found."}},
)
async def delete_thread(
    thread_id: UUID,
    service: AuthorizedRecommendationServiceDependency,
) -> ApiResponse[None]:
    await service.delete_conversation(thread_id)
    return ApiResponse(message="Conversation deleted.", data=None)
