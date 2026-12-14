import logging

import django_filters
from django.db.models import OuterRef, Q, Subquery
from rest_framework import generics
from rest_framework.filters import OrderingFilter
from rest_framework.pagination import LimitOffsetPagination
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework import status
from rest_framework.utils.urls import remove_query_param, replace_query_param
from chatbot.chat_auth import IsVerifiedCaller, VerifiedTokenAuthentication
from chatbot.constants.constants import (
    CHAT_HISTORY_CHECK_IN_DUE_KEY, CHAT_HISTORY_CHECK_INS_PARAM, CHAT_HISTORY_CHECK_INS_SOCKET,
    CHAT_HISTORY_LATEST_ID_KEY, CHAT_HISTORY_SESSION_PARAM, LOGGER_NAME,
)
from chatbot.filter.drf_filter import ChatSessionProfileFilter
from chatbot.parsers import StrictJSONParser
from chatbot.models import ChatSession, BotVernacular, SessionFlowName
from chatbot.models.company_models import CompanyChat, CompanyChatFeedback, Flow
from chatbot.serializer.base_serializer import ChatSessionSerializer
from chatbot.services.chat_bot_access import chat_bots
from chatbot.services.mip.due_check_ins import chat_was_quiet, has_due_check_in, send_due_check_ins
from chatbot.services.mip.indicator import annotate_mip_tag
from chatbot.serializer.company_serializer import (
    CompanyBotSerializer, BotVernacularSerializer,
    FlowLanguagesSerializer, FlowConnectionInfoSerializer
)
from chatbot.serializer.profile_serializer import (
    CompanyChatSerializer, CompanyChatFeedbackSerializer
)

logger = logging.getLogger(LOGGER_NAME)


def _with_latest_feedback(queryset):
    """Annotate each row with its latest feedback's thumbs_up/thumbs_down instead of
    prefetching the full (potentially unbounded, append-only) feedback history."""
    latest_feedback = CompanyChatFeedback.objects.filter(
        company_chat=OuterRef('pk')
    ).order_by('-created_at')
    return queryset.annotate(
        latest_thumbs_up=Subquery(latest_feedback.values('thumbs_up')[:1]),
        latest_thumbs_down=Subquery(latest_feedback.values('thumbs_down')[:1]),
    )


def _owned_sessions(user_id):
    """Sessions that belong to a user. A session made by create_chatsession carries only a
    profile; one made by the websocket path carries user_id (and often a profile)."""
    return ChatSession.objects.filter(Q(user_id=user_id) | Q(profile__userid=user_id))


class OwnerOnlyMixin:
    """Verified login required; reads are limited to the caller's own rows (T32, ISS-45).
    Read-only: the frontend never writes to these paths."""
    authentication_classes = [VerifiedTokenAuthentication]
    permission_classes = [IsVerifiedCaller]

    def owned_sessions(self):
        return _owned_sessions(self.request.user.user_id)


class OwnedChatMixin(OwnerOnlyMixin):
    def get_queryset(self):
        # CompanyChat.session is a plain string, not a foreign key, so match on the owner's session strings.
        return _with_latest_feedback(
            CompanyChat.objects.filter(session__in=self.owned_sessions().values('session'))
        )


class ChatHistoryPagination(LimitOffsetPagination):
    """
    The chat-history pages, with two changes for older frontends (requests without ?mip_check_ins=socket).
    Those frontends read only the page they get. CompanyChatListCreateView.list sets the two flags:
    - newest_history_page: a plain ?session= load (no limit, no offset) gets the chat's newest rows, still
      oldest first, instead of its oldest ones. A check-in that load sends is the newest row, so it is shown.
    - legacy_history_load: a page that starts inside the first `limit` rows links `previous` to exactly the
      rows before it (limit=<offset>), so paging back never repeats a row. DRF's own link asks for the first
      `limit` rows.
    The current frontend's requests keep DRF's behaviour.
    """

    def paginate_queryset(self, queryset, request, view=None):
        self.newest_page = getattr(view, 'newest_history_page', False)
        self.exact_previous = getattr(view, 'legacy_history_load', False)
        return super().paginate_queryset(queryset, request, view)

    def get_offset(self, request):
        if self.newest_page:
            return max(self.count - self.limit, 0)   # DRF counts the rows before it reads the offset
        return super().get_offset(request)

    def get_previous_link(self):
        if self.exact_previous and 0 < self.offset < self.limit:
            url = replace_query_param(self.request.build_absolute_uri(), self.limit_query_param, self.offset)
            return remove_query_param(url, self.offset_query_param)
        return super().get_previous_link()


class CompanyChatListCreateView(OwnedChatMixin, generics.ListAPIView):
    serializer_class = CompanyChatSerializer
    pagination_class = ChatHistoryPagination
    filter_backends = [django_filters.rest_framework.DjangoFilterBackend]
    filterset_fields = ['message', 'sender', 'receiver', 'session', 'status']
    # Set by list() for older frontends; read by ChatHistoryPagination.
    legacy_history_load = False
    newest_history_page = False

    def get_queryset(self):
        return super().get_queryset().order_by('created_at')

    def list(self, request, *args, **kwargs):
        if request.query_params.get(CHAT_HISTORY_CHECK_INS_PARAM) == CHAT_HISTORY_CHECK_INS_SOCKET:
            response = super().list(request, *args, **kwargs)
            if isinstance(response.data, dict):
                response.data.update(self._check_in_hint(request))
            return response
        # Older frontends read only the page they get. A plain ?session= load gets the chat's newest page, and
        # only that load sends due check-ins, so a check-in it saves is always on the page it returns.
        self.legacy_history_load = True
        self.newest_history_page = self._plain_session_load(request)
        if self.newest_history_page:
            self._send_due_mip_check_ins(request)
        return super().list(request, *args, **kwargs)

    def _plain_session_load(self, request):
        """True for ?session= with neither limit nor offset: how older frontends load a chat."""
        params = request.query_params
        return (bool(params.get(CHAT_HISTORY_SESSION_PARAM))
                and self.paginator.limit_query_param not in params
                and self.paginator.offset_query_param not in params)

    def _first_page_session(self, request):
        """The ?session= of a first-page history request, else None."""
        session_id = request.query_params.get(CHAT_HISTORY_SESSION_PARAM)
        offset_param = getattr(self.paginator, 'offset_query_param', None)
        if not session_id or request.query_params.get(offset_param, '0') not in ('', '0'):
            return None
        return session_id

    def _check_in_hint(self, request):
        """
        BE-05 with ?mip_check_ins=socket (the current frontend): write nothing, say whether a check-in
        is due (services/mip/due_check_ins.has_due_check_in) so the frontend opens the socket that
        delivers it, and give the chat's newest message id so a chat restored from browser storage can
        tell it is out of date. Only for the caller's own chat, on the first page. Never raises.
        """
        hint = {CHAT_HISTORY_CHECK_IN_DUE_KEY: False}
        session_id = self._first_page_session(request)
        if not session_id:
            return hint
        try:
            if not self.owned_sessions().filter(session=session_id).exists():
                return hint
            hint[CHAT_HISTORY_LATEST_ID_KEY] = (CompanyChat.objects.filter(session=session_id)
                                                .order_by('-pk').values_list('pk', flat=True).first())
            hint[CHAT_HISTORY_CHECK_IN_DUE_KEY] = has_due_check_in(session_id)
        except Exception:
            logger.exception('[mip] checking for due check-ins in chat %s failed while loading its history',
                             session_id)
        return hint

    def _send_due_mip_check_ins(self, request):
        """
        BE-05 for clients that don't send ?mip_check_ins=socket: when the frontend loads a chat's history
        (a plain ?session= load, see list), send that chat's due MIP check-ins first
        (services/mip/due_check_ins.py), so they come back as the last rows of the newest page
        (ChatHistoryPagination). Only for the caller's own chat, and only when the chat has been quiet: the
        frontend also calls this right after each bot reply. Never stops the history from loading.
        """
        session_id = self._first_page_session(request)
        if not session_id:
            return
        try:
            if self.owned_sessions().filter(session=session_id).exists() and chat_was_quiet(session_id):
                send_due_check_ins(session_id)
        except Exception:
            logger.exception('[mip] due check-ins for chat %s failed while loading its history', session_id)


class CompanyChatRetrieveUpdateDestroyView(OwnedChatMixin, generics.RetrieveAPIView):
    serializer_class = CompanyChatSerializer


class CompanyChatFeedbackCreateView(generics.CreateAPIView):
    """Create-only: FE always POSTs a new feedback row, never PATCH/PUT an existing one."""
    queryset = CompanyChatFeedback.objects.all()
    serializer_class = CompanyChatFeedbackSerializer
    parser_classes = [StrictJSONParser]


class CompanyBotListCreateView(generics.ListAPIView):
    """Public chat metadata only, for chat bots only (helper bots are not listed).
    Configuration is managed in Django admin."""

    permission_classes = [AllowAny]
    serializer_class = CompanyBotSerializer
    filter_backends = [django_filters.rest_framework.DjangoFilterBackend]
    filterset_fields = ['name', 'company__name', 'company__slug', 'route']

    def get_queryset(self):
        return chat_bots()


class CompanyBotRetrieveUpdateDestroyView(generics.RetrieveAPIView):
    permission_classes = [AllowAny]
    serializer_class = CompanyBotSerializer

    def get_queryset(self):
        return chat_bots()


class BotVernacularListCreateView(generics.ListAPIView):
    permission_classes = [AllowAny]
    queryset = BotVernacular.objects.all()
    serializer_class = BotVernacularSerializer
    filter_backends = [django_filters.rest_framework.DjangoFilterBackend]
    filterset_fields = ['company_bot', 'language', 'company_bot__route']


class BotVernacularRetrieveUpdateDestroyView(generics.RetrieveAPIView):
    permission_classes = [AllowAny]
    queryset = BotVernacular.objects.all()
    serializer_class = BotVernacularSerializer


def _annotate_first_user_message(qs):
    first_msg_sq = (
        CompanyChat.objects
        .filter(session=OuterRef('session'))
        .exclude(sender_id=1)
        .order_by('created_at')
        .values('message')[:1]
    )
    return qs.annotate(first_user_message=Subquery(first_msg_sq))


class OwnedSessionMixin(OwnerOnlyMixin):
    serializer_class = ChatSessionSerializer

    def get_queryset(self):
        # mip_tag: the chat's MIP tag in the sidebar (services/mip/indicator.py).
        return annotate_mip_tag(_annotate_first_user_message(self.owned_sessions()))


class ChatSessionListCreateView(OwnedSessionMixin, generics.ListAPIView):
    filter_backends = [django_filters.rest_framework.DjangoFilterBackend, ChatSessionProfileFilter, OrderingFilter]
    filterset_fields = ['session', 'project_id', 'user_id', 'profile', 'session_type']
    ordering_fields = ['updated_at', 'created_at', 'id']
    ordering = ['-updated_at']


class ChatSessionRetrieveUpdateDestroyView(OwnedSessionMixin, generics.RetrieveAPIView):
    filter_backends = [django_filters.rest_framework.DjangoFilterBackend]
    filterset_fields = ['session']


class ChatSessionRetrieveUpdateDestroyViewSession(OwnedSessionMixin, generics.RetrieveAPIView):
    lookup_field = 'session'


class FlowLanguagesView(generics.GenericAPIView):
    """
    API endpoint to get supported languages for a specific flow route.
    Query param: flow_route (required)
    Returns: List of language codes
    """
    serializer_class = FlowLanguagesSerializer
    
    def get(self, request, *args, **kwargs):
        flow_route = request.query_params.get('flow_route')
        
        if not flow_route:
            return Response(
                {'error': 'flow_route query parameter is required'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        try:
            flow = Flow.objects.get(
                flow_route=flow_route,
                active=True
            )
            
            serializer = self.get_serializer(flow)
            return Response(serializer.data)
            
        except Flow.DoesNotExist:
            return Response(
                {'error': 'Flow not found or inactive'},
                status=status.HTTP_404_NOT_FOUND
            )


class FlowConnectionInfoView(generics.GenericAPIView):
    """
    API endpoint to get websocket URL and bot route for a flow.
    Query param: flow_route (required)
    Returns: websocket_url, bot route, isParentFlow flag, children flows, and image configuration
    """
    serializer_class = FlowConnectionInfoSerializer
    
    def get(self, request, *args, **kwargs):
        flow_route = request.query_params.get('flow_route')
        
        if not flow_route:
            return Response(
                {'error': 'flow_route query parameter is required'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        try:
            flow = Flow.objects.select_related('bot', 'image_config').prefetch_related('child_flows').get(
                flow_route=flow_route
            )
            
            # Check if flow is active
            if not flow.active:
                return Response(
                    {'error': 'Flow is inactive'},
                    status=status.HTTP_400_BAD_REQUEST
                )
            
            serializer = self.get_serializer(flow)
            return Response(serializer.data)
            
        except Flow.DoesNotExist:
            return Response(
                {'error': 'Flow not found'},
                status=status.HTTP_404_NOT_FOUND
            )
