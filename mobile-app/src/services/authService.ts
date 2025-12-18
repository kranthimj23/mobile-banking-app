import api from './api';
import AsyncStorage from '@react-native-async-storage/async-storage';
import { AuthTokens, LoginRequest, RegisterRequest, ApiResponse, User } from '../types';

export const authService = {
  async login(credentials: LoginRequest): Promise<AuthTokens> {
    const response = await api.post<ApiResponse<AuthTokens>>('/auth/login', credentials);
    const tokens = response.data.data!;
    
    await AsyncStorage.setItem('accessToken', tokens.accessToken);
    await AsyncStorage.setItem('refreshToken', tokens.refreshToken);
    
    return tokens;
  },

  async register(data: RegisterRequest): Promise<AuthTokens> {
    const response = await api.post<ApiResponse<AuthTokens>>('/auth/register', data);
    const tokens = response.data.data!;
    
    await AsyncStorage.setItem('accessToken', tokens.accessToken);
    await AsyncStorage.setItem('refreshToken', tokens.refreshToken);
    
    return tokens;
  },

  async logout(): Promise<void> {
    try {
      const refreshToken = await AsyncStorage.getItem('refreshToken');
      if (refreshToken) {
        await api.post('/auth/logout', { refreshToken });
      }
    } finally {
      await AsyncStorage.multiRemove(['accessToken', 'refreshToken', 'user']);
    }
  },

  async getCurrentUser(): Promise<User> {
    const response = await api.get<ApiResponse<User>>('/auth/me');
    return response.data.data!;
  },

  async refreshToken(): Promise<AuthTokens> {
    const refreshToken = await AsyncStorage.getItem('refreshToken');
    const response = await api.post<ApiResponse<AuthTokens>>('/auth/refresh', { refreshToken });
    const tokens = response.data.data!;
    
    await AsyncStorage.setItem('accessToken', tokens.accessToken);
    await AsyncStorage.setItem('refreshToken', tokens.refreshToken);
    
    return tokens;
  },

  async isAuthenticated(): Promise<boolean> {
    const token = await AsyncStorage.getItem('accessToken');
    return !!token;
  },
};
